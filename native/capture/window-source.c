/*
 * airbridgewindowsrc - live GStreamer source showing one window, also when others cover it,
 * or one whole screen.
 *
 * Uses Windows.Graphics.Capture (Windows 10 1903 or newer).  GStreamer has this in
 * d3d11screencapturesrc too, but only in builds made with Microsoft's compiler.
 *
 *   handle        HWND of the window
 *   monitor       HMONITOR of a screen instead; used for screens that Windows turns (portrait),
 *                 whose pictures arrive here upright
 *   fps           pictures a second; the last picture is repeated when the window stands still
 *   show-cursor   draw the mouse pointer
 *
 * Output: BGRA textures on the graphics card, in the size the window has now.  A resized window
 * only changes the caps here; "d3d11convert add-borders=true" behind it fits every size into the
 * fixed picture that is encoded.  The device is taken from the pipeline, so pictures are born on
 * the graphics card that encodes them.
 *
 * A closed window ends the stream with an error, a minimised one keeps its last picture.
 *
 * Copyright (c) 2026 AirBridge contributors.  MIT License (see LICENSE).
 */
#define COBJMACROS
#define GST_USE_UNSTABLE_API
#define WIDL_using_Windows_Foundation
#define WIDL_using_Windows_Graphics
#define WIDL_using_Windows_Graphics_Capture
#define WIDL_using_Windows_Graphics_DirectX_Direct3D11

#include <initguid.h>
#include <windows.h>
#include <d3d11.h>
#include <d3d11_4.h>
#include <dxgi.h>
#include <roapi.h>
#include <winstring.h>
#include <windows.foundation.h>
#include <windows.graphics.capture.h>
#include <windows.graphics.capture.interop.h>
#include <windows.graphics.directx.direct3d11.h>
#include <windows.graphics.directx.direct3d11.interop.h>

#include <gst/gst.h>
#include <gst/base/gstpushsrc.h>
#include <gst/video/video.h>
#include <gst/d3d11/gstd3d11.h>

#include "window-source.h"

typedef __x_ABI_CWindows_CGraphics_CSizeInt32 WindowSize;

DEFINE_GUID(IID_Access, 0xa9b3d012, 0x3df2, 0x4ee3, 0xb8, 0xd1, 0x86, 0x95, 0xf4, 0x57, 0xd3, 0xc1);
DEFINE_GUID(IID_ItemInterop, 0x3628e81b, 0x3cac, 0x4c60, 0xb7, 0xf4, 0x23, 0xce, 0x0e, 0x0c, 0x33, 0x56);

/* Windows 11 24H2; not in the MinGW headers yet.  Without it Windows delivers at most 60 a second. */
DEFINE_GUID(IID_Session5, 0x67c0ea62, 0x1f85, 0x5061, 0x92, 0x5a, 0x23, 0x9b, 0xe0, 0xac, 0x09, 0xcb);
typedef struct Session5 Session5;
typedef struct {
    HRESULT (STDMETHODCALLTYPE *QueryInterface)(Session5 *, REFIID, void **);
    ULONG (STDMETHODCALLTYPE *AddRef)(Session5 *);
    ULONG (STDMETHODCALLTYPE *Release)(Session5 *);
    void *inspectable[3];
    HRESULT (STDMETHODCALLTYPE *get_MinUpdateInterval)(Session5 *, INT64 *);
    HRESULT (STDMETHODCALLTYPE *put_MinUpdateInterval)(Session5 *, INT64);      /* TimeSpan, 100 ns */
} Session5Vtbl;
struct Session5 { const Session5Vtbl *vtbl; };

typedef struct {
    GstPushSrc parent;

    guint64 handle;
    guint64 monitor;
    gint fps;
    gboolean show_cursor;

    GstD3D11Device *device;
    IDirect3DDevice *winrt_device;
    IGraphicsCaptureItem *item;
    IDirect3D11CaptureFramePool *frames;
    IGraphicsCaptureSession *session;
    WindowSize pool_size;                /* size of the textures Windows fills */

    GstBufferPool *pool;
    GstVideoInfo info;                   /* caps now, width 0 = none yet */
    GstBuffer *last;                     /* newest picture */
    gboolean minimised;
    guint64 slot;                        /* number of the next frame slot */

    GMutex lock;                         /* clock_id, flushing */
    GstClockID clock_id;
    gboolean flushing;
} WindowSrc;

typedef GstPushSrcClass WindowSrcClass;

enum { PROP_0, PROP_HANDLE, PROP_MONITOR, PROP_FPS, PROP_SHOW_CURSOR };

GST_DEBUG_CATEGORY_STATIC(window_src_debug);
#define GST_CAT_DEFAULT window_src_debug

static GstStaticPadTemplate src_template = GST_STATIC_PAD_TEMPLATE("src", GST_PAD_SRC, GST_PAD_ALWAYS,
    GST_STATIC_CAPS("video/x-raw(memory:D3D11Memory), format=(string)BGRA, width=(int)[1,32768], "
                    "height=(int)[1,32768], framerate=(fraction)[0/1,2147483647/1]"));

G_DEFINE_TYPE(WindowSrc, window_src, GST_TYPE_PUSH_SRC)
#define WINDOW_SRC(obj) ((WindowSrc *) (obj))

static HRESULT activation_factory(const WCHAR *name, REFIID iid, void **out)
{
    HSTRING text = NULL;
    HRESULT hr = WindowsCreateString(name, (UINT32) wcslen(name), &text);
    if (SUCCEEDED(hr)) {
        hr = RoGetActivationFactory(text, iid, out);
        WindowsDeleteString(text);
    }
    return hr;
}

static void close_object(IUnknown *object)
{
    IClosable *closable = NULL;
    if (object && SUCCEEDED(IUnknown_QueryInterface(object, &IID_IClosable, (void **) &closable))) {
        IClosable_Close(closable);
        IClosable_Release(closable);
    }
}

static HRESULT open_capture(WindowSrc *self)
{
    ID3D11Device *d3d = gst_d3d11_device_get_device_handle(self->device);
    ID3D11Multithread *threads = NULL;
    IDXGIDevice *dxgi = NULL;
    IInspectable *inspectable = NULL;
    IGraphicsCaptureItemInterop *interop = NULL;
    IDirect3D11CaptureFramePoolStatics2 *statics = NULL;
    HRESULT hr;

    /* Windows copies into our textures from a thread of its own */
    if (SUCCEEDED(ID3D11Device_QueryInterface(d3d, &IID_ID3D11Multithread, (void **) &threads))) {
        ID3D11Multithread_SetMultithreadProtected(threads, TRUE);
        ID3D11Multithread_Release(threads);
    }

    hr = ID3D11Device_QueryInterface(d3d, &IID_IDXGIDevice, (void **) &dxgi);
    if (FAILED(hr)) goto done;
    hr = CreateDirect3D11DeviceFromDXGIDevice(dxgi, &inspectable);
    if (FAILED(hr)) goto done;
    hr = IInspectable_QueryInterface(inspectable, &IID_IDirect3DDevice, (void **) &self->winrt_device);
    if (FAILED(hr)) goto done;

    hr = activation_factory(RuntimeClass_Windows_Graphics_Capture_GraphicsCaptureItem, &IID_ItemInterop,
                            (void **) &interop);
    if (FAILED(hr)) goto done;
    if (self->monitor) {
        hr = IGraphicsCaptureItemInterop_CreateForMonitor(interop, (HMONITOR) (guintptr) self->monitor,
                                                          &IID_IGraphicsCaptureItem, (void **) &self->item);
    } else {
        hr = IGraphicsCaptureItemInterop_CreateForWindow(interop, (HWND) (guintptr) self->handle,
                                                         &IID_IGraphicsCaptureItem, (void **) &self->item);
    }
    if (FAILED(hr)) goto done;
    IGraphicsCaptureItem_get_Size(self->item, &self->pool_size);
    self->pool_size.Width = MAX(1, self->pool_size.Width);
    self->pool_size.Height = MAX(1, self->pool_size.Height);

    hr = activation_factory(RuntimeClass_Windows_Graphics_Capture_Direct3D11CaptureFramePool,
                            &IID_IDirect3D11CaptureFramePoolStatics2, (void **) &statics);
    if (FAILED(hr)) goto done;
    hr = IDirect3D11CaptureFramePoolStatics2_CreateFreeThreaded(statics, self->winrt_device,
            DirectXPixelFormat_B8G8R8A8UIntNormalized, 2, self->pool_size, &self->frames);
    if (FAILED(hr)) goto done;
    hr = IDirect3D11CaptureFramePool_CreateCaptureSession(self->frames, self->item, &self->session);
    if (FAILED(hr)) goto done;

    /* Niceties that depend on the Windows version: without them it still works. */
    IGraphicsCaptureSession2 *session2 = NULL;
    if (SUCCEEDED(IGraphicsCaptureSession_QueryInterface(self->session, &IID_IGraphicsCaptureSession2,
                                                         (void **) &session2))) {
        IGraphicsCaptureSession2_put_IsCursorCaptureEnabled(session2, self->show_cursor);
        IGraphicsCaptureSession2_Release(session2);
    }
    IGraphicsCaptureSession3 *session3 = NULL;
    if (SUCCEEDED(IGraphicsCaptureSession_QueryInterface(self->session, &IID_IGraphicsCaptureSession3,
                                                         (void **) &session3))) {
        IGraphicsCaptureSession3_put_IsBorderRequired(session3, FALSE);     /* no yellow frame */
        IGraphicsCaptureSession3_Release(session3);
    }
    Session5 *session5 = NULL;
    if (SUCCEEDED(IGraphicsCaptureSession_QueryInterface(self->session, &IID_Session5, (void **) &session5))) {
        session5->vtbl->put_MinUpdateInterval(session5, 10000);             /* 1 ms */
        session5->vtbl->Release(session5);
    }
    hr = IGraphicsCaptureSession_StartCapture(self->session);

done:
    if (statics) IDirect3D11CaptureFramePoolStatics2_Release(statics);
    if (interop) IGraphicsCaptureItemInterop_Release(interop);
    if (inspectable) IInspectable_Release(inspectable);
    if (dxgi) IDXGIDevice_Release(dxgi);
    return hr;
}

static void drop_pool(WindowSrc *self)
{
    if (self->pool) {
        gst_buffer_pool_set_active(self->pool, FALSE);
        gst_clear_object(&self->pool);
    }
}

static gboolean window_src_stop(GstBaseSrc *base)
{
    WindowSrc *self = WINDOW_SRC(base);
    if (self->session) {
        close_object((IUnknown *) self->session);
        IGraphicsCaptureSession_Release(self->session);
        self->session = NULL;
    }
    if (self->frames) {
        close_object((IUnknown *) self->frames);
        IDirect3D11CaptureFramePool_Release(self->frames);
        self->frames = NULL;
    }
    if (self->item) {
        IGraphicsCaptureItem_Release(self->item);
        self->item = NULL;
    }
    if (self->winrt_device) {
        IDirect3DDevice_Release(self->winrt_device);
        self->winrt_device = NULL;
    }
    gst_clear_buffer(&self->last);
    drop_pool(self);
    gst_clear_object(&self->device);
    return TRUE;
}

/* Posts the error itself when what we show no longer exists. */
static gboolean still_there(WindowSrc *self)
{
    if (self->monitor) {
        MONITORINFO info = { .cbSize = sizeof(info) };
        if (GetMonitorInfoW((HMONITOR) (guintptr) self->monitor, &info)) return TRUE;
        GST_ELEMENT_ERROR(self, RESOURCE, NOT_FOUND, ("The screen was removed"), (NULL));
    } else {
        if (IsWindow((HWND) (guintptr) self->handle)) return TRUE;
        GST_ELEMENT_ERROR(self, RESOURCE, NOT_FOUND, ("The window was closed"), (NULL));
    }
    return FALSE;
}

static gboolean window_src_start(GstBaseSrc *base)
{
    WindowSrc *self = WINDOW_SRC(base);

    gst_video_info_init(&self->info);
    self->slot = 0;
    self->minimised = FALSE;
    if (!still_there(self)) {
        return FALSE;
    }
    if (!gst_d3d11_ensure_element_data(GST_ELEMENT(self), -1, &self->device)) {
        GST_ELEMENT_ERROR(self, RESOURCE, NOT_FOUND, ("No graphics card for the window capture"), (NULL));
        return FALSE;
    }
    HRESULT hr = open_capture(self);
    if (FAILED(hr)) {
        GST_ELEMENT_ERROR(self, RESOURCE, OPEN_READ, ("Windows does not allow capturing this"),
                          ("0x%08lx", (unsigned long) hr));
        window_src_stop(base);
        return FALSE;
    }
    return TRUE;
}

/* The next picture size: caps for downstream and a pool of textures. */
static gboolean set_size(WindowSrc *self, gint width, gint height)
{
    if (self->pool && GST_VIDEO_INFO_WIDTH(&self->info) == width && GST_VIDEO_INFO_HEIGHT(&self->info) == height) {
        return TRUE;
    }
    drop_pool(self);
    GstCaps *caps = gst_caps_new_simple("video/x-raw", "format", G_TYPE_STRING, "BGRA", "width", G_TYPE_INT, width,
        "height", G_TYPE_INT, height, "framerate", GST_TYPE_FRACTION, self->fps, 1,
        "pixel-aspect-ratio", GST_TYPE_FRACTION, 1, 1, NULL);
    gst_caps_set_features(caps, 0, gst_caps_features_new(GST_CAPS_FEATURE_MEMORY_D3D11_MEMORY, NULL));
    gboolean ok = gst_video_info_from_caps(&self->info, caps) && gst_base_src_set_caps(GST_BASE_SRC(self), caps);
    if (ok) {
        self->pool = gst_d3d11_buffer_pool_new(self->device);
        GstStructure *config = gst_buffer_pool_get_config(self->pool);
        GstD3D11AllocationParams *params = gst_d3d11_allocation_params_new(self->device, &self->info,
            GST_D3D11_ALLOCATION_FLAG_DEFAULT, D3D11_BIND_SHADER_RESOURCE | D3D11_BIND_RENDER_TARGET, 0);
        gst_buffer_pool_config_set_params(config, caps, (guint) GST_VIDEO_INFO_SIZE(&self->info), 0, 0);
        gst_buffer_pool_config_set_d3d11_allocation_params(config, params);
        gst_d3d11_allocation_params_free(params);
        ok = gst_buffer_pool_set_config(self->pool, config) && gst_buffer_pool_set_active(self->pool, TRUE);
    }
    gst_caps_unref(caps);
    return ok;
}

/* A new texture in the current size; `source` NULL = black. */
static gboolean keep_picture(WindowSrc *self, ID3D11Texture2D *source, gint width, gint height)
{
    GstBuffer *buffer = NULL;
    if (!set_size(self, width, height) ||
        gst_buffer_pool_acquire_buffer(self->pool, &buffer, NULL) != GST_FLOW_OK) {
        return FALSE;
    }
    GstMapInfo map;
    GstMemory *memory = gst_buffer_peek_memory(buffer, 0);
    if (!gst_memory_map(memory, &map, GST_MAP_WRITE | GST_MAP_D3D11)) {
        gst_buffer_unref(buffer);
        return FALSE;
    }
    ID3D11DeviceContext *context = gst_d3d11_device_get_device_context_handle(self->device);
    gst_d3d11_device_lock(self->device);
    if (source) {
        D3D11_BOX box = { 0, 0, 0, (UINT) width, (UINT) height, 1 };
        ID3D11DeviceContext_CopySubresourceRegion(context, (ID3D11Resource *) map.data,
            gst_d3d11_memory_get_subresource_index(GST_D3D11_MEMORY_CAST(memory)), 0, 0, 0,
            (ID3D11Resource *) source, 0, &box);
    } else {
        const FLOAT black[4] = { 0, 0, 0, 1 };
        ID3D11RenderTargetView *view = gst_d3d11_memory_get_render_target_view(GST_D3D11_MEMORY_CAST(memory), 0);
        if (view) ID3D11DeviceContext_ClearRenderTargetView(context, view, black);
    }
    gst_d3d11_device_unlock(self->device);
    gst_memory_unmap(memory, &map);
    gst_buffer_replace(&self->last, buffer);
    gst_buffer_unref(buffer);
    return TRUE;
}

/* Takes the newest picture Windows has for us, if there is one. */
static gboolean fetch_picture(WindowSrc *self)
{
    IDirect3D11CaptureFrame *frame = NULL, *next = NULL;
    HRESULT hr;
    while (SUCCEEDED(hr = IDirect3D11CaptureFramePool_TryGetNextFrame(self->frames, &next)) && next) {
        if (frame) {
            close_object((IUnknown *) frame);
            IDirect3D11CaptureFrame_Release(frame);
        }
        frame = next;
        next = NULL;
    }
    if (!frame) {
        return SUCCEEDED(hr);            /* a lost graphics card must not leave a frozen picture */
    }
    gboolean ok = TRUE, resized = FALSE;
    WindowSize size = { 0, 0 };
    IDirect3DSurface *surface = NULL;
    IDirect3DDxgiInterfaceAccess *access = NULL;
    ID3D11Texture2D *texture = NULL;
    IDirect3D11CaptureFrame_get_ContentSize(frame, &size);
    if (size.Width > 0 && size.Height > 0 &&
        SUCCEEDED(IDirect3D11CaptureFrame_get_Surface(frame, &surface)) &&
        SUCCEEDED(IDirect3DSurface_QueryInterface(surface, &IID_Access, (void **) &access)) &&
        SUCCEEDED(IDirect3DDxgiInterfaceAccess_GetInterface(access, &IID_ID3D11Texture2D, (void **) &texture))) {
        resized = size.Width != self->pool_size.Width || size.Height != self->pool_size.Height;
        /* a window that grew does not fit into this texture yet: take what is there */
        ok = keep_picture(self, texture, MIN(size.Width, self->pool_size.Width),
                          MIN(size.Height, self->pool_size.Height));
    }
    if (texture) ID3D11Texture2D_Release(texture);
    if (access) IDirect3DDxgiInterfaceAccess_Release(access);
    if (surface) IDirect3DSurface_Release(surface);
    close_object((IUnknown *) frame);
    IDirect3D11CaptureFrame_Release(frame);
    if (resized) {
        self->pool_size = size;
        ok = SUCCEEDED(IDirect3D11CaptureFramePool_Recreate(self->frames, self->winrt_device,
                           DirectXPixelFormat_B8G8R8A8UIntNormalized, 2, size)) && ok;
    }
    return ok;
}

/* Sleeps until the next frame slot; returns its running time, or NONE when told to stop. */
static GstClockTime wait_for_slot(WindowSrc *self)
{
    GstClock *clock = gst_element_get_clock(GST_ELEMENT(self));
    if (!clock) {
        return GST_CLOCK_TIME_NONE;
    }
    GstClockTime base = gst_element_get_base_time(GST_ELEMENT(self));
    GstClockTime now = gst_clock_get_time(clock);
    now = now > base ? now - base : 0;
    guint64 current = gst_util_uint64_scale(now, self->fps, GST_SECOND);
    if (self->slot <= current) {
        self->slot = current + 1;                /* late or just started: no catching up */
    }
    GstClockTime due = gst_util_uint64_scale(self->slot, GST_SECOND, self->fps);
    self->slot++;

    g_mutex_lock(&self->lock);
    if (self->flushing) {
        g_mutex_unlock(&self->lock);
        gst_object_unref(clock);
        return GST_CLOCK_TIME_NONE;
    }
    GstClockID id = self->clock_id = gst_clock_new_single_shot_id(clock, base + due);
    g_mutex_unlock(&self->lock);
    GstClockReturn ret = gst_clock_id_wait(id, NULL);
    g_mutex_lock(&self->lock);
    self->clock_id = NULL;
    g_mutex_unlock(&self->lock);
    gst_clock_id_unref(id);
    gst_object_unref(clock);
    return ret == GST_CLOCK_UNSCHEDULED ? GST_CLOCK_TIME_NONE : due;
}

static GstFlowReturn window_src_create(GstPushSrc *push, GstBuffer **out)
{
    WindowSrc *self = WINDOW_SRC(push);

    GstClockTime due = wait_for_slot(self);
    if (!GST_CLOCK_TIME_IS_VALID(due)) {
        return GST_FLOW_FLUSHING;
    }
    if (!still_there(self)) {
        return GST_FLOW_ERROR;
    }
    gboolean minimised = !self->monitor && IsIconic((HWND) (guintptr) self->handle);
    if (minimised != self->minimised) {
        self->minimised = minimised;
        if (minimised) {
            GST_ELEMENT_WARNING(self, RESOURCE, READ, ("The window is minimised"), (NULL));
        } else {
            GST_ELEMENT_INFO(self, RESOURCE, READ, ("The window is back"), (NULL));
        }
    }
    /* while minimised Windows may still send a tiny picture of the title bar: keep the last good one */
    if (!minimised && !fetch_picture(self)) {
        GST_ELEMENT_ERROR(self, RESOURCE, READ, ("The window capture stopped working"), (NULL));
        return GST_FLOW_ERROR;
    }
    if (!self->last && !keep_picture(self, NULL, self->pool_size.Width, self->pool_size.Height)) {
        GST_ELEMENT_ERROR(self, RESOURCE, READ, ("The window capture could not start"), (NULL));
        return GST_FLOW_ERROR;
    }
    GstBuffer *buffer = gst_buffer_copy(self->last);         /* shares the texture */
    GST_BUFFER_PTS(buffer) = due;
    GST_BUFFER_DTS(buffer) = GST_CLOCK_TIME_NONE;
    GST_BUFFER_DURATION(buffer) = gst_util_uint64_scale(1, GST_SECOND, self->fps);
    *out = buffer;
    return GST_FLOW_OK;
}

static gboolean window_src_unlock(GstBaseSrc *base)
{
    WindowSrc *self = WINDOW_SRC(base);
    g_mutex_lock(&self->lock);
    self->flushing = TRUE;
    if (self->clock_id) gst_clock_id_unschedule(self->clock_id);
    g_mutex_unlock(&self->lock);
    return TRUE;
}

static gboolean window_src_unlock_stop(GstBaseSrc *base)
{
    WindowSrc *self = WINDOW_SRC(base);
    g_mutex_lock(&self->lock);
    self->flushing = FALSE;
    g_mutex_unlock(&self->lock);
    return TRUE;
}

/* The caps are set with each new window size, not negotiated at the start. */
static gboolean window_src_negotiate(GstBaseSrc *base)
{
    return TRUE;
}

static gboolean window_src_query(GstBaseSrc *base, GstQuery *query)
{
    WindowSrc *self = WINDOW_SRC(base);
    if (GST_QUERY_TYPE(query) == GST_QUERY_CONTEXT &&
        gst_d3d11_handle_context_query(GST_ELEMENT(self), query, self->device)) {
        return TRUE;
    }
    return GST_BASE_SRC_CLASS(window_src_parent_class)->query(base, query);
}

static void window_src_set_context(GstElement *element, GstContext *context)
{
    WindowSrc *self = WINDOW_SRC(element);
    gst_d3d11_handle_set_context(element, context, -1, &self->device);
    GST_ELEMENT_CLASS(window_src_parent_class)->set_context(element, context);
}

static void window_src_set_property(GObject *object, guint id, const GValue *value, GParamSpec *spec)
{
    WindowSrc *self = WINDOW_SRC(object);
    switch (id) {
    case PROP_HANDLE: self->handle = g_value_get_uint64(value); break;
    case PROP_MONITOR: self->monitor = g_value_get_uint64(value); break;
    case PROP_FPS: self->fps = g_value_get_int(value); break;
    case PROP_SHOW_CURSOR: self->show_cursor = g_value_get_boolean(value); break;
    default: G_OBJECT_WARN_INVALID_PROPERTY_ID(object, id, spec);
    }
}

static void window_src_get_property(GObject *object, guint id, GValue *value, GParamSpec *spec)
{
    WindowSrc *self = WINDOW_SRC(object);
    switch (id) {
    case PROP_HANDLE: g_value_set_uint64(value, self->handle); break;
    case PROP_MONITOR: g_value_set_uint64(value, self->monitor); break;
    case PROP_FPS: g_value_set_int(value, self->fps); break;
    case PROP_SHOW_CURSOR: g_value_set_boolean(value, self->show_cursor); break;
    default: G_OBJECT_WARN_INVALID_PROPERTY_ID(object, id, spec);
    }
}

static void window_src_finalize(GObject *object)
{
    g_mutex_clear(&WINDOW_SRC(object)->lock);
    G_OBJECT_CLASS(window_src_parent_class)->finalize(object);
}

static void window_src_class_init(WindowSrcClass *klass)
{
    GObjectClass *object = G_OBJECT_CLASS(klass);
    GstElementClass *element = GST_ELEMENT_CLASS(klass);
    GstBaseSrcClass *base = GST_BASE_SRC_CLASS(klass);
    GParamFlags flags = (GParamFlags) (G_PARAM_READWRITE | G_PARAM_STATIC_STRINGS);

    object->set_property = window_src_set_property;
    object->get_property = window_src_get_property;
    object->finalize = window_src_finalize;
    g_object_class_install_property(object, PROP_HANDLE,
        g_param_spec_uint64("handle", "Handle", "HWND of the window", 0, G_MAXUINT64, 0, flags));
    g_object_class_install_property(object, PROP_MONITOR,
        g_param_spec_uint64("monitor", "Monitor", "HMONITOR of a screen, instead of a window", 0, G_MAXUINT64, 0, flags));
    g_object_class_install_property(object, PROP_FPS,
        g_param_spec_int("fps", "FPS", "Pictures a second", 1, 1000, 60, flags));
    g_object_class_install_property(object, PROP_SHOW_CURSOR,
        g_param_spec_boolean("show-cursor", "Show cursor", "Draw the mouse pointer", TRUE, flags));

    gst_element_class_add_static_pad_template(element, &src_template);
    gst_element_class_set_static_metadata(element, "Window source", "Source/Video", "Captures one window",
                                          "AirBridge contributors");
    element->set_context = window_src_set_context;
    base->start = window_src_start;
    base->stop = window_src_stop;
    base->negotiate = window_src_negotiate;
    base->unlock = window_src_unlock;
    base->unlock_stop = window_src_unlock_stop;
    base->query = window_src_query;
    GST_PUSH_SRC_CLASS(klass)->create = window_src_create;
    GST_DEBUG_CATEGORY_INIT(window_src_debug, "airbridgewindowsrc", 0, "window capture");
}

static void window_src_init(WindowSrc *self)
{
    g_mutex_init(&self->lock);
    self->fps = 60;
    self->show_cursor = TRUE;
    gst_base_src_set_live(GST_BASE_SRC(self), TRUE);
    gst_base_src_set_format(GST_BASE_SRC(self), GST_FORMAT_TIME);
}

gboolean window_source_register(void)
{
    /* streaming threads that come later belong to this multi-threaded apartment too */
    RoInitialize(RO_INIT_MULTITHREADED);
    return gst_element_register(NULL, "airbridgewindowsrc", GST_RANK_NONE, window_src_get_type());
}
