/*
 * airbridge-capture - screen/audio capture + hardware encode helper for AirBridge.
 *
 * Runs a GStreamer pipeline given on the command line and writes every encoded
 * buffer that reaches the app sinks to stdout as a framed record, so the
 * controlling process never has to parse an elementary stream (which would
 * cost a frame of latency to find access-unit boundaries).
 *
 *   airbridge-capture.exe "<pipeline>"
 *   airbridge-capture.exe --encoders [kind]    lists the video encoders of this PC (see list_encoders)
 *
 * The pipeline must contain   appsink name=vsink   (H.264/H.265, stream-format
 * avc/hvc1, alignment au),    appsink name=asink   (audio), or both.
 * The video encoder should be named "enc" so its bitrate can be changed live.
 * Besides GStreamer's elements it can use airbridgewindowsrc (window-source.c).
 *
 * Record layout (little endian), 16-byte header followed by the payload:
 *     0  'A' 'B'
 *     2  type      1 = video codec config   payload: u32 width, u32 height,
 *                                            u32 fps_n, u32 fps_d, codec_data
 *                  2 = video access unit    (length-prefixed NAL units)
 *                  3 = audio frame
 *                  4 = audio codec config   payload: caps string
 *                  9 = log message (UTF-8 text)
 *     3  flags     bit0 = key frame, bit1 = HEVC
 *     4  u32       payload length
 *     8  u64       capture time in QueryPerformanceCounter nanoseconds
 *
 * Commands on stdin (one per line):
 *     K                     force a key frame
 *     B <kbit/s> [<vbv>]    change the encoder bitrate (and VBV size in kbit)
 *     Q                     quit
 *
 * Copyright (c) 2026 AirBridge contributors.  MIT License (see LICENSE).
 */
#include <gst/gst.h>
#include <gst/app/gstappsink.h>
#include <gst/video/video.h>

#include <fcntl.h>
#include <io.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <windows.h>

#include "window-source.h"

enum { REC_VCODEC = 1, REC_VIDEO = 2, REC_AUDIO = 3, REC_ACODEC = 4, REC_LOG = 9 };
enum { FLAG_KEY = 1, FLAG_HEVC = 2 };

static GMainLoop *loop;
static GstElement *pipeline;
static HANDLE out_handle;
static CRITICAL_SECTION out_lock;
static LARGE_INTEGER qpc_freq;
static GstCaps *last_vcaps;
static GstCaps *last_acaps;
static int exit_code = 0;
static gboolean debug_age = FALSE;

/* This helper always runs without a window, which Windows 11 treats as "background":
 * it may then ignore our 1 ms timer request (frame pacing falls back to the 64 Hz
 * system tick) and park us on efficiency cores.  Opt out of both. */
static void disable_power_throttling(void)
{
    struct {
        ULONG Version;
        ULONG ControlMask;
        ULONG StateMask;
    } state = { 1, 0x1 | 0x4, 0 };   /* EXECUTION_SPEED | IGNORE_TIMER_RESOLUTION -> off */
    typedef BOOL (WINAPI *SetInfoFn)(HANDLE, int, LPVOID, DWORD);
    HMODULE kernel32 = GetModuleHandleW(L"kernel32.dll");
    SetInfoFn set_info = kernel32 ? (SetInfoFn) (void *) GetProcAddress(kernel32, "SetProcessInformation") : NULL;
    if (!set_info) {
        return;
    }
    if (!set_info(GetCurrentProcess(), 4 /* ProcessPowerThrottling */, &state, sizeof(state))) {
        state.ControlMask = 0x1;     /* Windows 10: only the execution-speed bit exists */
        set_info(GetCurrentProcess(), 4, &state, sizeof(state));
    }
}

static guint64 qpc_ns(void)
{
    LARGE_INTEGER now;
    QueryPerformanceCounter(&now);
    return gst_util_uint64_scale(now.QuadPart, GST_SECOND, qpc_freq.QuadPart);
}

/* Set once we are told to quit: nothing more is written from then on. */
static volatile LONG quitting = 0;

/* When the parent stops reading, a streaming thread can sit in WriteFile on the full
 * stdout pipe, and stopping the pipeline would wait for it forever.  So while quitting,
 * keep cancelling that write (a clean exit then takes ~80 ms); if the pipeline still has
 * not wound down after 0.6 s, leave anyway - the system releases the encoder and capture
 * sessions. */
static volatile DWORD writer_tid = 0;      /* thread currently inside WriteFile, or 0 */

static DWORD WINAPI quit_thread(LPVOID param)
{
    for (int i = 0; i < 120; i++) {
        /* stdout is a synchronous handle, so a blocked write is cancelled through its
         * thread (CancelIoEx on the handle does not reach it) */
        DWORD tid = writer_tid;
        if (tid) {
            HANDLE thread = OpenThread(THREAD_TERMINATE, FALSE, tid);
            if (thread) {
                CancelSynchronousIo(thread);
                CloseHandle(thread);
            }
        }
        Sleep(5);
    }
    /* not ExitProcess: DLL detach handlers can wait on locks the stuck threads hold */
    TerminateProcess(GetCurrentProcess(), (UINT) exit_code);
    return 0;
}

static gboolean quit_loop(gpointer data)
{
    if (loop) {
        g_main_loop_quit(loop);
    }
    return G_SOURCE_REMOVE;
}

/* Callable from any thread, any number of times. */
static void begin_quit(void)
{
    if (InterlockedExchange(&quitting, 1) == 0) {
        CreateThread(NULL, 0, quit_thread, NULL, 0, NULL);
    }
    g_idle_add(quit_loop, NULL);     /* queued, so it also works before the loop is running */
}

static gboolean write_all(const guint8 *data, gsize len)
{
    while (len > 0) {
        DWORD written = 0;
        DWORD chunk = len > 0x40000000 ? 0x40000000 : (DWORD) len;
        if (quitting) {
            return FALSE;
        }
        if (!WriteFile(out_handle, data, chunk, &written, NULL) || written == 0) {
            if (!quitting) {
                fprintf(stderr, "[airbridge-capture] WriteFile failed: err=%lu written=%lu chunk=%lu\n",
                        GetLastError(), written, chunk);
                fflush(stderr);
            }
            return FALSE;
        }
        data += written;
        len -= written;
    }
    return TRUE;
}

/* Writes one record; `extra` (optional) is emitted between header and payload. */
static void write_record(guint8 type, guint8 flags, guint64 ts, const guint8 *extra, gsize extra_len,
                         const guint8 *payload, gsize payload_len)
{
    guint8 header[16];
    guint32 total = (guint32) (extra_len + payload_len);
    if (quitting) {
        return;
    }
    header[0] = 'A';
    header[1] = 'B';
    header[2] = type;
    header[3] = flags;
    GST_WRITE_UINT32_LE(header + 4, total);
    GST_WRITE_UINT64_LE(header + 8, ts);

    EnterCriticalSection(&out_lock);
    writer_tid = GetCurrentThreadId();
    gboolean ok = write_all(header, sizeof(header));
    if (ok && extra_len) ok = write_all(extra, extra_len);
    if (ok && payload_len) ok = write_all(payload, payload_len);
    writer_tid = 0;
    LeaveCriticalSection(&out_lock);
    if (!ok) {
        /* the reader went away: nothing left to do */
        begin_quit();
    }
}

static void log_msg(const char *fmt, ...)
{
    va_list args;
    va_start(args, fmt);
    gchar *text = g_strdup_vprintf(fmt, args);
    va_end(args);
    write_record(REC_LOG, 0, qpc_ns(), NULL, 0, (const guint8 *) text, strlen(text));
    g_free(text);
}

/* ---- exact capture times ------------------------------------------------------
 * The capture source stamps buffers with the *start of their frame slot*, which
 * can be most of a frame earlier than the moment the desktop image was grabbed.
 * A probe on the encoder's sink pad records the real time each frame enters the
 * encoder (the grab happened a fraction of a millisecond before); encoded frames
 * are matched back through their running time, which encoders preserve. */
#define STAMP_RING 64
static struct {
    GstClockTime running;
    guint64 qpc;
} stamps[STAMP_RING];
static guint stamp_pos = 0;
static CRITICAL_SECTION stamp_lock;

static GstPadProbeReturn stamp_probe(GstPad *pad, GstPadProbeInfo *info, gpointer user_data)
{
    GstBuffer *buffer = GST_PAD_PROBE_INFO_BUFFER(info);
    if (!buffer || !GST_BUFFER_PTS_IS_VALID(buffer)) {
        return GST_PAD_PROBE_OK;
    }
    GstEvent *event = gst_pad_get_sticky_event(pad, GST_EVENT_SEGMENT, 0);
    if (!event) {
        return GST_PAD_PROBE_OK;
    }
    const GstSegment *segment = NULL;
    gst_event_parse_segment(event, &segment);
    GstClockTime running = gst_segment_to_running_time(segment, GST_FORMAT_TIME, GST_BUFFER_PTS(buffer));
    gst_event_unref(event);
    if (GST_CLOCK_TIME_IS_VALID(running)) {
        EnterCriticalSection(&stamp_lock);
        stamps[stamp_pos % STAMP_RING].running = running;
        stamps[stamp_pos % STAMP_RING].qpc = qpc_ns();
        stamp_pos++;
        LeaveCriticalSection(&stamp_lock);
    }
    return GST_PAD_PROBE_OK;
}

static gboolean lookup_stamp(GstClockTime running, guint64 *qpc)
{
    gboolean found = FALSE;
    EnterCriticalSection(&stamp_lock);
    for (guint i = 0; i < STAMP_RING; i++) {
        GstClockTime have = stamps[i].running;
        if (stamps[i].qpc && (have > running ? have - running : running - have) < 1000) {
            *qpc = stamps[i].qpc;
            found = TRUE;
            break;
        }
    }
    LeaveCriticalSection(&stamp_lock);
    return found;
}

/* Capture time of a buffer expressed on the QueryPerformanceCounter timeline.
 *
 * Encoders shift buffer timestamps by a large constant (and compensate in the
 * segment) so that DTS never goes negative; the capture moment is therefore the
 * buffer's *running time*, which only the sample's segment can recover. */
static guint64 buffer_capture_time(GstElement *sink, GstSample *sample, GstBuffer *buffer)
{
    guint64 now = qpc_ns();
    GstClockTime pts = GST_BUFFER_PTS(buffer);
    if (!GST_CLOCK_TIME_IS_VALID(pts)) {
        return now;
    }
    GstClockTime running = pts;
    GstSegment *segment = sample ? gst_sample_get_segment(sample) : NULL;
    if (segment && segment->format == GST_FORMAT_TIME) {
        running = gst_segment_to_running_time(segment, GST_FORMAT_TIME, pts);
        if (!GST_CLOCK_TIME_IS_VALID(running)) {
            return now;
        }
    }
    guint64 stamped = 0;
    if (lookup_stamp(running, &stamped) && stamped <= now) {
        return stamped;          /* exact: when this frame entered the encoder */
    }
    GstClock *clock = gst_element_get_clock(sink);
    if (!clock) {
        return now;
    }
    GstClockTime base = gst_element_get_base_time(sink);
    GstClockTime clock_now = gst_clock_get_time(clock);
    gst_object_unref(clock);
    GstClockTime captured = base + running;
    if (clock_now <= captured) {
        return now;
    }
    guint64 age = clock_now - captured;
    if (age > 2 * GST_SECOND) {
        return now;   /* nonsense timestamp, do not trust it */
    }
    return now - age;
}

static GstFlowReturn on_video_sample(GstAppSink *sink, gpointer user_data)
{
    GstSample *sample = gst_app_sink_pull_sample(sink);
    if (!sample) {
        return GST_FLOW_EOS;
    }
    GstBuffer *buffer = gst_sample_get_buffer(sample);
    GstCaps *caps = gst_sample_get_caps(sample);
    guint8 flags = 0;

    if (caps) {
        GstStructure *s = gst_caps_get_structure(caps, 0);
        if (gst_structure_has_name(s, "video/x-h265")) {
            flags |= FLAG_HEVC;
        }
        if (!last_vcaps || !gst_caps_is_equal(last_vcaps, caps)) {
            gint width = 0, height = 0, fps_n = 0, fps_d = 1;
            const GValue *codec_data = gst_structure_get_value(s, "codec_data");
            gst_structure_get_int(s, "width", &width);
            gst_structure_get_int(s, "height", &height);
            gst_structure_get_fraction(s, "framerate", &fps_n, &fps_d);
            if (codec_data && GST_VALUE_HOLDS_BUFFER(codec_data)) {
                GstBuffer *cd = gst_value_get_buffer(codec_data);
                GstMapInfo map;
                if (gst_buffer_map(cd, &map, GST_MAP_READ)) {
                    guint8 geometry[16];
                    GST_WRITE_UINT32_LE(geometry, (guint32) width);
                    GST_WRITE_UINT32_LE(geometry + 4, (guint32) height);
                    GST_WRITE_UINT32_LE(geometry + 8, (guint32) fps_n);
                    GST_WRITE_UINT32_LE(geometry + 12, (guint32) fps_d);
                    write_record(REC_VCODEC, flags, buffer_capture_time(GST_ELEMENT(sink), sample, buffer),
                                 geometry, sizeof(geometry), map.data, map.size);
                    gst_buffer_unmap(cd, &map);
                }
            }
            gst_caps_replace(&last_vcaps, caps);
        }
    }

    if (buffer) {
        GstMapInfo map;
        if (!GST_BUFFER_FLAG_IS_SET(buffer, GST_BUFFER_FLAG_DELTA_UNIT)) {
            flags |= FLAG_KEY;
        }
        if (gst_buffer_map(buffer, &map, GST_MAP_READ)) {
            guint64 captured = buffer_capture_time(GST_ELEMENT(sink), sample, buffer);
            if (debug_age) {
                /* AIRBRIDGE_DEBUG_AGE=1: report how old frames are when they leave the pipeline */
                static guint64 sum = 0, worst = 0;
                static guint count = 0;
                guint64 age = qpc_ns() - captured;
                sum += age;
                if (age > worst) worst = age;
                if (++count == 240) {
                    log_msg("age at sink: avg %.2f ms, max %.2f ms", sum / 240.0 / 1e6, worst / 1e6);
                    sum = worst = 0;
                    count = 0;
                }
            }
            write_record(REC_VIDEO, flags, captured, NULL, 0, map.data, map.size);
            gst_buffer_unmap(buffer, &map);
        }
    }
    gst_sample_unref(sample);
    return GST_FLOW_OK;
}

static GstFlowReturn on_audio_sample(GstAppSink *sink, gpointer user_data)
{
    GstSample *sample = gst_app_sink_pull_sample(sink);
    if (!sample) {
        return GST_FLOW_EOS;
    }
    GstBuffer *buffer = gst_sample_get_buffer(sample);
    GstCaps *caps = gst_sample_get_caps(sample);
    if (caps && (!last_acaps || !gst_caps_is_equal(last_acaps, caps))) {
        gchar *text = gst_caps_to_string(caps);
        write_record(REC_ACODEC, 0, qpc_ns(), NULL, 0, (const guint8 *) text, strlen(text));
        g_free(text);
        gst_caps_replace(&last_acaps, caps);
    }
    if (buffer) {
        GstMapInfo map;
        if (gst_buffer_map(buffer, &map, GST_MAP_READ)) {
            write_record(REC_AUDIO, 0, buffer_capture_time(GST_ELEMENT(sink), sample, buffer), NULL, 0, map.data, map.size);
            gst_buffer_unmap(buffer, &map);
        }
    }
    gst_sample_unref(sample);
    return GST_FLOW_OK;
}

static gboolean on_bus_message(GstBus *bus, GstMessage *message, gpointer user_data)
{
    switch (GST_MESSAGE_TYPE(message)) {
    case GST_MESSAGE_ERROR: {
        GError *error = NULL;
        gchar *debug = NULL;
        gst_message_parse_error(message, &error, &debug);
        log_msg("ERROR from %s: %s (%s)", GST_OBJECT_NAME(message->src), error ? error->message : "?",
                debug ? debug : "");
        g_clear_error(&error);
        g_free(debug);
        exit_code = 2;
        g_main_loop_quit(loop);
        break;
    }
    case GST_MESSAGE_WARNING: {
        GError *error = NULL;
        gchar *debug = NULL;
        gst_message_parse_warning(message, &error, &debug);
        log_msg("WARNING from %s: %s", GST_OBJECT_NAME(message->src), error ? error->message : "?");
        g_clear_error(&error);
        g_free(debug);
        break;
    }
    case GST_MESSAGE_INFO: {
        GError *error = NULL;
        gst_message_parse_info(message, &error, NULL);
        log_msg("INFO from %s: %s", GST_OBJECT_NAME(message->src), error ? error->message : "?");
        g_clear_error(&error);
        break;
    }
    case GST_MESSAGE_EOS:
        log_msg("end of stream");
        g_main_loop_quit(loop);
        break;
    case GST_MESSAGE_STATE_CHANGED:
        if (GST_MESSAGE_SRC(message) == GST_OBJECT(pipeline)) {
            GstState old_state, new_state;
            gst_message_parse_state_changed(message, &old_state, &new_state, NULL);
            if (new_state == GST_STATE_PLAYING) {
                log_msg("PLAYING");
            }
        }
        break;
    default:
        break;
    }
    return TRUE;
}

/* ---- live bitrate --------------------------------------------------------------
 * Commands use kbit/s and kbit; the encoders each have their own units.
 *   nvd3d11h26xenc, amfh26xenc, qsvh26xenc   kbit/s, changed on the fly
 *   openh264enc                              bit/s, changed on the fly
 *   mfh26xenc                                kbit/s and a VBV in bytes, only read when it starts:
 *                                            it is restarted between two pictures (~a key frame) */
static guint restart_kbps = 0;           /* what a restarted encoder runs at, 0 = as in the pipeline */

static GstPadProbeReturn restart_encoder(GstPad *before, GstPadProbeInfo *info, gpointer user_data)
{
    GstElement *enc = user_data;
    GstPad *sink = gst_element_get_static_pad(enc, "sink");
    /* unlinked and linked again, the pad sends its caps and segment to the fresh encoder */
    gst_pad_unlink(before, sink);
    gst_element_set_locked_state(enc, TRUE);
    gst_element_set_state(enc, GST_STATE_NULL);
    g_object_set(enc, "bitrate", restart_kbps, NULL);
    gst_element_set_locked_state(enc, FALSE);
    gst_element_sync_state_with_parent(enc);
    gst_pad_link(before, sink);
    gst_object_unref(sink);
    return GST_PAD_PROBE_REMOVE;
}

static void set_bitrate(GstElement *enc, guint kbps, guint vbv_kbit)
{
    GObjectClass *klass = G_OBJECT_GET_CLASS(enc);
    GstElementFactory *factory = gst_element_get_factory(enc);
    const gchar *name = factory ? GST_OBJECT_NAME(factory) : "";
    if (!g_object_class_find_property(klass, "bitrate")) {
        return;
    }
    if (g_str_has_prefix(name, "openh264")) {
        g_object_set(enc, "bitrate", kbps * 1000, NULL);
    } else if (g_str_has_prefix(name, "mfh26")) {
        /* every restart is a visible hiccup: small steps are not worth one */
        guint now = 0;
        g_object_get(enc, "bitrate", &now, NULL);
        if (kbps * 5 > now * 4 && kbps * 5 < now * 6) {
            return;
        }
        restart_kbps = kbps;
        GstPad *sink = gst_element_get_static_pad(enc, "sink");
        GstPad *before = gst_pad_get_peer(sink);
        gst_object_unref(sink);
        if (!before) {
            return;
        }
        gst_pad_add_probe(before, GST_PAD_PROBE_TYPE_BLOCK_DOWNSTREAM, restart_encoder,
                          gst_object_ref(enc), gst_object_unref);
        gst_object_unref(before);
    } else if (vbv_kbit > 0 && g_object_class_find_property(klass, "vbv-buffer-size")) {
        g_object_set(enc, "bitrate", kbps, "vbv-buffer-size", vbv_kbit, NULL);
    } else {
        g_object_set(enc, "bitrate", kbps, NULL);
    }
    log_msg("bitrate set to %u kbit/s", kbps);
}

typedef struct {
    char kind;
    guint value;
    guint value2;
} Command;

static gboolean run_command(gpointer data)
{
    Command *cmd = data;
    switch (cmd->kind) {
    case 'K': {
        GstElement *sink = gst_bin_get_by_name(GST_BIN(pipeline), "vsink");
        if (sink) {
            GstEvent *event = gst_video_event_new_upstream_force_key_unit(GST_CLOCK_TIME_NONE, TRUE, 0);
            GstPad *pad = gst_element_get_static_pad(sink, "sink");
            gst_pad_push_event(pad, event);
            gst_object_unref(pad);
            gst_object_unref(sink);
        }
        break;
    }
    case 'B': {
        GstElement *enc = gst_bin_get_by_name(GST_BIN(pipeline), "enc");
        if (enc && cmd->value > 0) set_bitrate(enc, cmd->value, cmd->value2);
        if (enc) gst_object_unref(enc);
        break;
    }
    default:
        break;
    }
    g_free(cmd);
    return G_SOURCE_REMOVE;
}

static DWORD WINAPI stdin_thread(LPVOID param)
{
    char line[128];
    while (fgets(line, sizeof(line), stdin)) {
        if (line[0] == 'Q') {
            break;
        }
        Command *cmd = g_new0(Command, 1);
        cmd->kind = line[0];
        if (line[0] == 'B') {
            char *rest = NULL;
            cmd->value = (guint) strtoul(line + 1, &rest, 10);
            cmd->value2 = rest ? (guint) strtoul(rest, NULL, 10) : 0;   /* optional VBV size */
        }
        g_idle_add(run_command, cmd);
    }
    /* "Q", or stdin closed because the parent is gone: shut down */
    begin_quit();
    return 0;
}

/* ---- AIRBRIDGE_DEBUG_AGE=1: per-stage frame age, to find where latency hides ---- */
typedef struct {
    const char *label;
    guint64 sum;
    guint64 worst;
    guint count;
} AgeProbe;

static GstPadProbeReturn age_probe(GstPad *pad, GstPadProbeInfo *info, gpointer user_data)
{
    AgeProbe *probe = user_data;
    GstBuffer *buffer = GST_PAD_PROBE_INFO_BUFFER(info);
    if (!buffer || !GST_BUFFER_PTS_IS_VALID(buffer)) {
        return GST_PAD_PROBE_OK;
    }
    GstEvent *event = gst_pad_get_sticky_event(pad, GST_EVENT_SEGMENT, 0);
    if (!event) {
        return GST_PAD_PROBE_OK;
    }
    const GstSegment *segment = NULL;
    gst_event_parse_segment(event, &segment);
    GstClockTime running = gst_segment_to_running_time(segment, GST_FORMAT_TIME, GST_BUFFER_PTS(buffer));
    gst_event_unref(event);
    GstClock *clock = gst_element_get_clock(pipeline);
    if (!clock || !GST_CLOCK_TIME_IS_VALID(running)) {
        if (clock) gst_object_unref(clock);
        return GST_PAD_PROBE_OK;
    }
    GstClockTime now = gst_clock_get_time(clock);
    gst_object_unref(clock);
    GstClockTime stamp = gst_element_get_base_time(pipeline) + running;
    guint64 age = now > stamp ? now - stamp : 0;
    probe->sum += age;
    if (age > probe->worst) probe->worst = age;
    if (++probe->count == 240) {
        log_msg("age at %s: avg %.2f ms, max %.2f ms", probe->label, probe->sum / 240.0 / 1e6,
                probe->worst / 1e6);
        probe->sum = probe->worst = 0;
        probe->count = 0;
    }
    return GST_PAD_PROBE_OK;
}

static void add_age_probe(const char *element, const char *pad_name, const char *label)
{
    GstElement *elem = gst_bin_get_by_name(GST_BIN(pipeline), element);
    if (!elem) {
        return;
    }
    GstPad *pad = gst_element_get_static_pad(elem, pad_name);
    if (pad) {
        AgeProbe *probe = g_new0(AgeProbe, 1);
        probe->label = label;
        gst_pad_add_probe(pad, GST_PAD_PROBE_TYPE_BUFFER, age_probe, probe, NULL);
        gst_object_unref(pad);
    }
    gst_object_unref(elem);
}

static gboolean attach_sink(const char *name, GstFlowReturn (*callback)(GstAppSink *, gpointer))
{
    GstElement *sink = gst_bin_get_by_name(GST_BIN(pipeline), name);
    if (!sink) {
        return FALSE;
    }
    /* never block the encoder and never hold stale frames */
    g_object_set(sink, "sync", FALSE, "max-buffers", 4, "drop", FALSE, "emit-signals", TRUE,
                 "enable-last-sample", FALSE, NULL);
    g_signal_connect(sink, "new-sample", G_CALLBACK(callback), NULL);
    gst_object_unref(sink);
    return TRUE;
}

/* --encoders: one line per H.264/H.265 encoder element that exists on this PC:
 *     <element> TAB <LUID of its graphics card, 0 = none> TAB <name>
 * A plugin only offers elements the hardware and driver really have.  With a kind (nvenc, amf, qsv, mf,
 * software) only that one's plugin is loaded, so its driver's faults cannot hide the others.  Without one, two
 * are left out: Media Foundation's (mfh26*) take two seconds to look up, and loading Intel's (qsvh26*) makes
 * some of its drivers damage our memory (see INTEL_FAULT in airbridge/encoders.py). */
static const struct {
    const char *kind;
    const char *prefix;
} encoder_kinds[] = {
    { "nvenc", "nvd3d11h26" }, { "amf", "amfh26" }, { "qsv", "qsvh26" }, { "mf", "mfh26" }, { "software", "openh26" },
};

static int list_encoders(const char *kind)
{
    const char *prefix = NULL;
    if (kind) {
        for (gsize i = 0; i < G_N_ELEMENTS(encoder_kinds); i++) {
            if (strcmp(kind, encoder_kinds[i].kind) == 0) {
                prefix = encoder_kinds[i].prefix;
            }
        }
        if (!prefix) {
            fprintf(stderr, "unknown kind of encoder: %s\n", kind);
            return 64;
        }
    }
    GList *factories = gst_element_factory_list_get_elements(
        GST_ELEMENT_FACTORY_TYPE_ENCODER | GST_ELEMENT_FACTORY_TYPE_MEDIA_VIDEO, GST_RANK_NONE);
    for (GList *item = factories; item; item = item->next) {
        GstElementFactory *factory = GST_ELEMENT_FACTORY(item->data);
        const gchar *name = GST_OBJECT_NAME(factory);
        if (!strstr(name, "h264") && !strstr(name, "h265")) {
            continue;
        }
        if (prefix ? !g_str_has_prefix(name, prefix)
                   : g_str_has_prefix(name, "mfh26") || g_str_has_prefix(name, "qsvh26")) {
            continue;
        }
        if (g_str_has_prefix(name, "d3d12") || g_str_has_prefix(name, "vulkan")) {
            continue;                    /* not used by AirBridge, and slow to load */
        }
        GstElement *element = gst_element_factory_create(factory, NULL);
        if (!element) {
            continue;
        }
        gint64 luid = 0;
        if (g_object_class_find_property(G_OBJECT_GET_CLASS(element), "adapter-luid")) {
            g_object_get(element, "adapter-luid", &luid, NULL);
        }
        printf("%s\t%" G_GINT64_FORMAT "\t%s\n", name, luid,
               gst_element_factory_get_metadata(factory, GST_ELEMENT_METADATA_LONGNAME));
        fflush(stdout);
        gst_object_unref(element);
    }
    gst_plugin_feature_list_free(factories);
    return 0;
}

/* The last step.  Not "return" from main: that ends quit_thread first and then runs the DLLs' detach
 * handlers, and a graphics driver that waits there for one of its threads would keep us for ever. */
static int leave(int code)
{
    fflush(stdout);
    fflush(stderr);
    TerminateProcess(GetCurrentProcess(), (UINT) code);
    return code;
}

int main(int argc, char **argv)
{
    GError *error = NULL;

    out_handle = GetStdHandle(STD_OUTPUT_HANDLE);
    _setmode(_fileno(stdout), _O_BINARY);
    InitializeCriticalSection(&out_lock);
    InitializeCriticalSection(&stamp_lock);
    QueryPerformanceFrequency(&qpc_freq);
    debug_age = g_getenv("AIRBRIDGE_DEBUG_AGE") != NULL;
    disable_power_throttling();

    gst_init(&argc, &argv);
    if (argc < 2) {
        fprintf(stderr, "usage: airbridge-capture \"<gstreamer pipeline with appsink name=vsink or asink>\"\n");
        return 64;
    }

    if (strcmp(argv[1], "--encoders") == 0) {
        return leave(list_encoders(argc > 2 ? argv[2] : NULL));
    }
    window_source_register();

    /* Before anything that loads a graphics driver: if that hangs and the parent goes away or says "Q",
     * this thread still ends us.  Commands wait until the loop runs. */
    CreateThread(NULL, 0, stdin_thread, NULL, 0, NULL);

    /* Encoding must not be starved by whatever is rendering on this PC. */
    SetPriorityClass(GetCurrentProcess(), ABOVE_NORMAL_PRIORITY_CLASS);

    /* The capture source sleeps until each frame slot.  With Windows' default
     * 15.6 ms timer granularity those wake-ups overshoot by several ms, which
     * adds latency and makes frame pacing irregular; ask for 1 ms. */
    timeBeginPeriod(1);

    pipeline = gst_parse_launch(argv[1], &error);
    if (!pipeline) {
        log_msg("ERROR could not build pipeline: %s", error ? error->message : "unknown");
        return leave(3);
    }
    if (error) {
        log_msg("WARNING while building pipeline: %s", error->message);
        g_clear_error(&error);
    }

    gboolean video = attach_sink("vsink", on_video_sample);
    gboolean audio = attach_sink("asink", on_audio_sample);
    if (!video && !audio) {
        log_msg("ERROR the pipeline has no appsink named vsink or asink");
        return leave(3);
    }
    {
        GstElement *enc = gst_bin_get_by_name(GST_BIN(pipeline), "enc");
        if (enc) {
            GstPad *pad = gst_element_get_static_pad(enc, "sink");
            if (pad) {
                gst_pad_add_probe(pad, GST_PAD_PROBE_TYPE_BUFFER, stamp_probe, NULL, NULL);
                gst_object_unref(pad);
            }
            gst_object_unref(enc);
        }
    }
    if (debug_age) {
        add_age_probe("src", "src", "source out");
        add_age_probe("enc", "sink", "encoder in");
        add_age_probe("enc", "src", "encoder out");
    }

    loop = g_main_loop_new(NULL, FALSE);
    GstBus *bus = gst_element_get_bus(pipeline);
    gst_bus_add_watch(bus, on_bus_message, NULL);
    gst_object_unref(bus);

    GstStateChangeReturn sret = gst_element_set_state(pipeline, GST_STATE_PLAYING);
    if (sret == GST_STATE_CHANGE_FAILURE) {
        GstMessage *reason;                  /* the loop that reports errors never ran */
        gboolean said = FALSE;
        bus = gst_element_get_bus(pipeline);
        if ((reason = gst_bus_pop_filtered(bus, GST_MESSAGE_ERROR))) {     /* the first says why */
            GError *why = NULL;
            gst_message_parse_error(reason, &why, NULL);
            log_msg("ERROR from %s: %s", GST_OBJECT_NAME(reason->src), why ? why->message : "?");
            said = TRUE;
            g_clear_error(&why);
            gst_message_unref(reason);
        }
        gst_object_unref(bus);
        if (!said) log_msg("ERROR pipeline refused to start");
        exit_code = 4;
    } else {
        g_main_loop_run(loop);
    }

    begin_quit();                    /* whatever ended the loop: stop writing, never hang below */
    gst_element_set_state(pipeline, GST_STATE_NULL);
    gst_object_unref(pipeline);
    timeEndPeriod(1);
    return leave(exit_code);
}
