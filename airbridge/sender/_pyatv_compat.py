"""Compatibility shims for the installed pyatv / srptools versions.

pyatv 0.18.0 constructs ``srptools.SRPClientSession(context, private)`` with the
private value passed *positionally*, but srptools 2.0.0 made ``private`` a
keyword-only argument.  That raises::

    TypeError: SRPClientSession.__init__() takes 2 positional arguments but 3 were given

during AirPlay pair-setup (step1).  Every other srptools API pyatv uses is
unchanged, so we only wrap the constructor to accept the positional form again
and forward it as a keyword.  Importing this module applies the patch once.
"""
import srptools as _srptools

_Orig = _srptools.SRPClientSession


if not getattr(_Orig, "_airbridge_patched", False):

    class _CompatSRPClientSession(_Orig):  # type: ignore[misc, valid-type]
        """SRPClientSession that still accepts ``private`` positionally."""

        _airbridge_patched = True

        def __init__(self, srp_context, private="", **kwargs):
            private = kwargs.pop("private", private)
            super().__init__(srp_context, private=private, **kwargs)

    _srptools.SRPClientSession = _CompatSRPClientSession

    # pyatv modules did `from srptools import SRPClientSession`, so they hold
    # their own binding; rebind the name inside each one that uses it.
    for _modname in ("pyatv.auth.hap_srp", "pyatv.protocols.airplay.srp"):
        try:
            __import__(_modname)
            import sys as _sys

            setattr(_sys.modules[_modname], "SRPClientSession", _CompatSRPClientSession)
        except Exception:  # noqa: BLE001  (best effort; absence is harmless)
            pass
