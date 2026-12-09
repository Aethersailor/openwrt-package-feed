"""Keep private-feed FullCone requests queued while a new Snapshot module is published."""

from http.client import HTTPException
from subprocess import SubprocessError

from fastapi import HTTPException as APIError
from rq import Retry

from fullcone_status import FEED, TARGETS, official_profile, published_kernels


def uses_fullcone(request):
    if request.distro != "openwrt" or request.version != "SNAPSHOT" or request.target not in TARGETS:
        return False
    packages = request.packages_versions.keys() or request.packages
    if not any(p in ("kmod-nft-fullcone", "luci-app-fullcone") or p.startswith("luci-i18n-fullcone-")
               for p in packages):
        return False
    path = f"{FEED}/openwrt/apk/snapshots/packages/{TARGETS[request.target]}"
    return any(url.rstrip("/") in (path, path + "/packages.adb") for url in request.repositories.values())


def pin_revision(request, upstream):
    if not request.version_code and uses_fullcone(request):
        try:
            request.version_code = official_profile(request.target, upstream)["revision"]
        except (OSError, HTTPException, ValueError, KeyError) as error:
            raise APIError(503, "Could not resolve the current FullCone target revision") from error


def wait_for_module(request, job, upstream):
    try:
        current = official_profile(request.target, upstream)
        if request.version_code and request.version_code != current["revision"]:
            raise RuntimeError(f"Requested {request.version_code}, current Snapshot is {current['revision']}. "
                               "Refresh the upgrade request.")
        if published_kernels().get(request.target) == current["kernel"]:
            job.meta.pop("fullcone_wait", None)
            return None
        reason = f"Waiting for FullCone for {request.target} kernel {current['kernel']}"
    except (OSError, HTTPException, SubprocessError, ValueError, KeyError) as error:
        reason = f"Waiting to verify FullCone for {request.target}: {error}"
    if (job.number_of_retries or 0) >= 45:
        raise RuntimeError(f"{reason}. Timed out waiting for a compatible signed feed.")
    job.meta["fullcone_wait"] = reason
    job.save_meta()
    return Retry(max=45, interval=60)
