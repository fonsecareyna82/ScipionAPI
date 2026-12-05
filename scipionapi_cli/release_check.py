# ******************************************************************************
# *
# * Authors:     Yunior C. Fonseca Reyna
# *
# * Unidad de  Bioinformatica of Centro Nacional de Biotecnologia , CSIC
# *
# * This program is free software; you can redistribute it and/or modify
# * it under the terms of the GNU General Public License as published by
# * the Free Software Foundation; either version 3 of the License, or
# * (at your option) any later version.
# *
# * This program is distributed in the hope that it will be useful,
# * but WITHOUT ANY WARRANTY; without even the implied warranty of
# * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# * GNU General Public License for more details.
# *
# * You should have received a copy of the GNU General Public License
# * along with this program; if not, write to the Free Software
# * Foundation, Inc., 59 Temple Place, Suite 330, Boston, MA
# * 02111-1307  USA
# *
# *  All comments concerning this program package may be sent to the
# *  e-mail address 'scipion@cnb.csic.es'
# *
# ******************************************************************************
"""Whether a newer build of ScipionWeb is published than the one installed here.

A release can be published again under the same version (v4.0.0 is), so the build is told by the
checksums of its archives, which every update keeps in .env; an installation from before that is told by
dates (when the build was published against when this installation was last updated). Prints nothing:
the CLI (`scipionapi update --check`) and the API (its notice to administrators) both use it.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional
from urllib.parse import urljoin

INSTALLED_API_SHA_KEY = "SCIPIONAPI_INSTALLED_API_SHA256"
INSTALLED_WEB_SHA_KEY = "SCIPIONAPI_INSTALLED_WEB_SHA256"
LAST_UPDATE_AT_KEY = "SCIPIONAPI_LAST_UPDATE_AT"
CHECK_TIMEOUT_SECONDS = 20.0


def publishedRelease(env: Mapping[str, str], timeoutSec: float = CHECK_TIMEOUT_SECONDS) -> Dict[str, Any]:
    """The newest published release, as its manifest says: version, apiSha256, webSha256, publishedAt and
    where it was read. The address an administrator chose, else GitHub, else the CNB server."""
    from scipionapi_cli import update

    explicit = update.chosenBaseUrl(env.get("SCIPIONAPI_UPDATE_BASE_URL"),
                                    os.environ.get("SCIPIONAPI_UPDATE_BASE_URL"))
    errors = []
    sources = []
    if explicit:
        sources.append(("manifest", update._normalizeBaseUrl(explicit)))
    else:
        sources += [("github", update._githubRepo(dict(env))), ("manifest", update.DEFAULT_UPDATE_BASE_URL)]
    for kind, where in sources:
        try:
            if kind == "github":
                text = update._readUrlText(f"https://api.github.com/repos/{where}/releases?per_page=1",
                                           timeoutSec=timeoutSec)
                releases = json.loads(text)
                if not isinstance(releases, list) or not releases or not releases[0].get("tag_name"):
                    raise RuntimeError("no releases")
                baseUrl = f"https://github.com/{where}/releases/download/{releases[0]['tag_name']}/"
            else:
                baseUrl = where
            manifest = update._readJsonUrl(urljoin(baseUrl, update.DEFAULT_MANIFEST_NAME), timeoutSec=timeoutSec)
            return _fromManifest(manifest, baseUrl)
        except Exception as exc:
            errors.append(f"{where}: {exc}")
    raise RuntimeError("No release could be read (" + "; ".join(errors) + ")")


def _fromManifest(manifest: Mapping[str, Any], baseUrl: str) -> Dict[str, Any]:
    from scipionapi_cli import update

    version = update._normalizeVersionTag(str(manifest.get("latest") or ""))
    releases = manifest.get("releases") if isinstance(manifest.get("releases"), dict) else {}
    release = releases.get(version)
    if version == "latest" or not isinstance(release, dict):
        raise RuntimeError("the manifest names no latest release")
    _apiFile, apiSha = update._manifestFileEntry(release.get("api"), "")
    _webFile, webSha = update._manifestFileEntry(release.get("web"), "")
    return {"version": version, "apiSha256": apiSha or "", "webSha256": webSha or "",
            "publishedAt": str(release.get("generatedAt") or manifest.get("generatedAt") or ""),
            "source": baseUrl}


def _parseTime(value: str) -> Optional[datetime]:
    for pattern in ("%Y-%m-%dT%H:%M:%SZ", "%Y%m%dT%H%M%SZ"):
        try:
            return datetime.strptime(value.strip(), pattern).replace(tzinfo=timezone.utc)
        except (ValueError, AttributeError):
            continue
    return None


def compare(installed: Mapping[str, str], published: Mapping[str, Any]) -> str:
    """'newer' (a build to update to), 'current' or 'unknown' (nothing to tell them apart)."""
    apiSha, webSha = installed.get(INSTALLED_API_SHA_KEY, ""), installed.get(INSTALLED_WEB_SHA_KEY, "")
    if apiSha and published.get("apiSha256"):
        same = apiSha == published["apiSha256"] and (not webSha or not published.get("webSha256")
                                                     or webSha == published["webSha256"])
        return "current" if same else "newer"
    publishedAt = _parseTime(str(published.get("publishedAt") or ""))
    updatedAt = _parseTime(str(installed.get(LAST_UPDATE_AT_KEY) or ""))
    if publishedAt and updatedAt:
        return "newer" if publishedAt > updatedAt else "current"
    return "unknown"


def checkForUpdate(installed: Mapping[str, str], timeoutSec: float = CHECK_TIMEOUT_SECONDS) -> Dict[str, Any]:
    """The newest published release and, as state, how it stands against this installation."""
    published = publishedRelease(installed, timeoutSec=timeoutSec)
    return {**published, "state": compare(installed, published)}


def describe(result: Mapping[str, Any]) -> str:
    when = _parseTime(str(result.get("publishedAt") or ""))
    published = when.strftime("%Y-%m-%d %H:%M UTC") if when else "an unknown date"
    if result["state"] == "newer":
        return f"A newer build of ScipionWeb {result['version']} is available (published {published})."
    if result["state"] == "current":
        return f"ScipionWeb is up to date ({result['version']}, published {published})."
    return (f"The newest build is ScipionWeb {result['version']} (published {published}); this installation "
            "does not record which build it has, the next update will.")
