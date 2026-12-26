"""Google Drive v3 adapter for unattended backups with a signed-in gcloud account.

The connector adapter uses the same requests and verification, without gcloud.
Never write authorization headers, refresh tokens or resumable URLs to disk.
"""

import json
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

import native_vault as v

BASE = "https://www.googleapis.com/drive/v3/"
UPLOAD = (
    "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&fields=id"
)
FIELDS = "id,name,mimeType,parents,shared,driveId,trashed,capabilities(canShare),permissions(type,role,emailAddress),size,sha256Checksum,shortcutDetails(targetId)"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def normalize(raw):
    return {
        "id": raw["id"],
        "title": raw["name"],
        "parent_ids": raw.get("parents", []),
        "shared": raw["shared"],
        "drive_id": raw.get("driveId"),
        "trashed": raw["trashed"],
        "mime_type": raw["mimeType"],
        "permissions": raw.get("permissions", []),
        "current_user_can_share": raw["capabilities"]["canShare"],
        "shortcut_target_id": raw.get("shortcutDetails", {}).get("targetId"),
        "size": raw.get("size"),
        "sha256_checksum": raw.get("sha256Checksum"),
    }


class Google:
    def __init__(self, owner):
        self.owner = v.account(owner)
        self.opener = urllib.request.build_opener(NoRedirect)
        self.token = None

    def _auth(self):
        gcloud = shutil.which("gcloud")
        v.require(gcloud, "install Google Cloud CLI and sign in with Drive access")
        result = subprocess.run(
            [gcloud, "auth", "print-access-token", "--account", self.owner, "--quiet"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=90,
            check=False,
        )
        token = result.stdout.decode("ascii").strip()
        v.require(
            result.returncode == 0 and token and not any(x.isspace() for x in token),
            "sign in with gcloud auth login --enable-gdrive-access for this account",
        )
        self.token = token

    def sign_in(self):
        gcloud = shutil.which("gcloud")
        v.require(gcloud, "install Google Cloud CLI before Google sign-in")
        # The embedded Python loader consumes stdin. Use the controlling terminal
        # only for this explicitly requested interactive command.
        with open("/dev/tty", "r+b", buffering=0) as terminal:
            result = subprocess.run(
                [
                    gcloud,
                    "auth",
                    "login",
                    self.owner,
                    "--enable-gdrive-access",
                    "--no-activate",
                ],
                stdin=terminal,
                stdout=terminal,
                stderr=terminal,
                check=False,
            )
        v.require(result.returncode == 0, "Google sign-in was cancelled or failed")

    def request(
        self,
        method,
        url,
        *,
        body=None,
        headers=None,
        limit=v.CONTROL,
        accept=(),
        raw=False,
    ):
        # Never forward a token to a URL from an index or a redirect.
        v.require(
            url.startswith((BASE, "https://www.googleapis.com/upload/drive/v3/files?")),
            "invalid Google API endpoint",
        )
        fields = dict(headers or {})
        if isinstance(body, dict):
            body = v.serialize(body)
            fields["Content-Type"] = "application/json"
        for attempt in range(4):
            if not self.token:
                self._auth()
            request = urllib.request.Request(
                url,
                data=body,
                method=method,
                headers={**fields, "Authorization": "Bearer " + self.token},
            )
            try:
                with self.opener.open(request, timeout=300) as response:
                    data = response.read(limit + 1)
                    v.require(len(data) <= limit, "Drive response exceeds bound")
                    return (
                        (dict(response.headers.items()), data)
                        if raw
                        else json.loads(data)
                    )
            except urllib.error.HTTPError as exc:
                code = exc.code
                exc.close()
                if code in accept:
                    return None
                if code == 401:
                    self.token = None
                elif code not in {408, 429, 500, 502, 503, 504}:
                    raise ValueError(
                        f"Drive API HTTP {code}; check sign-in, access and quota"
                    ) from None
            except OSError:
                pass
            if attempt < 3:
                time.sleep(2**attempt)
        raise ValueError("Drive transfer interrupted; rerun the same command") from None

    def owner_check(self):
        user = self.request("GET", BASE + "about?fields=user(emailAddress)")
        v.require(user["user"]["emailAddress"] == self.owner, "wrong Google account")

    def metadata(self, item_id, *, missing_ok=False):
        query = urllib.parse.urlencode({"fields": FIELDS})
        info = self.request(
            "GET",
            BASE + "files/" + v.checked_id(item_id) + "?" + query,
            accept=(404,) if missing_ok else (),
        )
        return normalize(info) if info is not None else None

    def _children(self, parent, condition):
        query = {
            "q": f"'{v.checked_id(parent)}' in parents and trashed = false and {condition}",
            "spaces": "drive",
            "pageSize": 1000,
            "fields": "nextPageToken,incompleteSearch,files(id,name,mimeType)",
        }
        seen = set()
        for _ in range(100):
            page = self.request("GET", BASE + "files?" + urllib.parse.urlencode(query))
            v.require(not page.get("incompleteSearch"), "incomplete Drive search")
            yield from page["files"]
            token = page.get("nextPageToken")
            if not token:
                return
            v.require(
                isinstance(token, str) and token not in seen, "invalid Drive page"
            )
            seen.add(token)
            query["pageToken"] = token
        raise ValueError("excessive Drive listing; specify a commit ID")

    def groups(self, root):
        groups = {}
        for f in self._children(root, f"mimeType = '{v.FOLDER}'"):
            match = v.GROUP.fullmatch(f["name"])
            if not match:
                continue
            number = v.pack.number(int(match[1]), 1, v.MAX_GENERATIONS)
            v.require(
                number not in groups, "multiple Drive chains; specify a commit ID"
            )
            groups[number] = (f["name"], v.checked_id(f["id"]))
        v.require(
            not groups or len(groups) == max(groups),
            "missing generation in Drive listing",
        )
        return groups

    def latest(self, root):
        """Locate a candidate. Only remote_chain can authenticate its contents."""
        self.owner_check()
        v.validate_folder(self.metadata(root), self.owner)
        groups = self.groups(root)
        v.require(groups, "no Drive generations found")
        group, folder = groups[len(groups)]
        v.validate_folder(self.metadata(folder), self.owner, root, group)
        name = group + "-commit.bin"
        matches = [
            v.checked_id(f["id"])
            for f in self._children(folder, f"name = '{name}'")
            if f["name"] == name and f["mimeType"] == v.BINARY
        ]
        v.require(
            len(matches) == 1,
            "latest generation has no unique commit; resume backup or specify a commit ID",
        )
        return matches[0], groups

    def reserve(self, journal):
        if not journal.exists():
            v.clean_interrupted_write(journal)
            res = self.request(
                "GET", BASE + "files/generateIds?count=1&space=drive&type=files"
            )
            v.save(journal, {"id": v.checked_id(res["ids"][0])})
        return v.checked_id(v.read(journal)["id"])

    def create(self, journal, name, parent=None, *, data=None):
        # Reserve and persist the Drive ID BEFORE a provider write. If the network
        # drops after the write, a subsequent run can safely resolve that exact ID.
        item_id = self.reserve(journal)
        if self.metadata(item_id, missing_ok=True) is None:
            group = v.GROUP.fullmatch(name)
            if data is None and group:
                groups = self.groups(parent)
                v.require(
                    len(groups) + 1 == int(group[1])
                    and all(g[0][:3] == name[:3] for g in groups.values()),
                    "Drive generation conflict; use the original backup state",
                )
            attrs = {
                "id": item_id,
                "name": name,
                "mimeType": v.FOLDER if data is None else v.BINARY,
            }
            if parent:
                attrs["parents"] = [v.checked_id(parent)]
            if data is None:
                self.request(
                    "POST", BASE + "files?fields=id", body=attrs, accept=(409,)
                )
            else:
                init = self.request(
                    "POST",
                    UPLOAD,
                    body=attrs,
                    raw=True,
                    accept=(409,),
                    headers={
                        "X-Upload-Content-Type": v.BINARY,
                        "X-Upload-Content-Length": str(len(data)),
                    },
                )
                if init is not None:
                    location = next(
                        (s for k, s in init[0].items() if k.lower() == "location"), ""
                    )
                    v.require(
                        location.startswith(
                            "https://www.googleapis.com/upload/drive/v3/files?"
                        ),
                        "invalid Google upload location",
                    )
                    self.request(
                        "PUT",
                        location,
                        body=data,
                        headers={"Content-Type": v.BINARY},
                        accept=(409,),
                    )
        return item_id

    def perform(self, actions):
        self.owner_check()
        for i, action in enumerate(actions, 1):
            operation = action["op"]
            dest = action["write"]
            if operation == "metadata":
                result = self.metadata(action["id"])
                v.save(dest, result)
            elif operation == "download":
                _, data = self.request(
                    "GET",
                    BASE + "files/" + v.checked_id(action["id"]) + "?alt=media",
                    raw=True,
                    limit=action["bytes"],
                )
                v.require(
                    len(data) == action["bytes"]
                    and (not action["sha256"] or v.pack.sha(data) == action["sha256"]),
                    "Drive readback checksum mismatch",
                )
                v.store_private(dest, data)
            elif operation in {"upload", "folder"}:
                data = (
                    v.read_piece(action["path"], action)
                    if operation == "upload"
                    else None
                )
                item_id = self.create(
                    dest.with_suffix(".reserved"),
                    action["name"],
                    action["parent"],
                    data=data,
                )
                v.save(dest, {"id": item_id})
            else:
                raise ValueError("unknown Drive request")
            if i % 10 == 0:
                v.history.progress_event(
                    "drive_transfer", action=operation, completed=i, total=len(actions)
                )
