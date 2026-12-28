"""Offline packaging. Only 'verify' reads the build service and public main."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.request
import zipfile

REPO = "yazaki-tatsuya/web-ai-chatbot"
PROJECT = "3d944a50-50dc-423b-af2c-2fbddbdea5ee"
MAIN = "refs/heads/main"
CI = ("IndividualCI", "BatchedCI")
ALLOW = ("requirements.txt", "scenarios.json", "session_store.py", "test_OpenAI_WebUI.py",
         *("templates/" + k + ".html" for k in (
            "feedback", "feedbacks", "history", "home", "modes", "practice", "scenarios",
            "session_not_found", "shelves")))


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def git(*args):
    return subprocess.check_output(["git", "--no-replace-objects", *args],
                                   env={k: v for k, v in os.environ.items()
                                        if k != "READ_BUILD_TOKEN"})


def sha(data):
    return hashlib.sha256(data).hexdigest()


def source(e, cd=False):
    ref, reason = e["BUILD_SOURCEBRANCH"], e["BUILD_REASON"]
    commit = git("rev-parse", "HEAD").decode().strip()
    require(e["BUILD_REPOSITORY_NAME"].lower() == REPO and
            e["BUILD_REPOSITORY_PROVIDER"] == "GitHub", "repository")
    require(e["SYSTEM_TEAMPROJECTID"].lower() == PROJECT, "project")
    require(commit == e["BUILD_SOURCEVERSION"] and re.fullmatch("[a-f0-9]{40}", commit), "checkout")
    require(re.fullmatch("[1-9][0-9]*", e["BUILD_BUILDID"]), "run")
    if cd:
        require(e["SYSTEM_DEFINITIONID"] == "13", "CD definition")
        require(reason == "Manual" and ref == MAIN, "manual main only")
    else:
        require(e["SYSTEM_DEFINITIONID"] == "12", "CI definition")
        if reason == "PullRequest":
            pr = re.fullmatch(r"refs/pull/([1-9][0-9]*)/merge", ref)
            require(pr and len(git("show", "-s", "--format=%P", commit).split()) == 2, "PR merge")
            number = e.get("SYSTEM_PULLREQUEST_PULLREQUESTNUMBER")
            target = e.get("SYSTEM_PULLREQUEST_TARGETBRANCH")
            require(not number or number == pr[1], "PR number")
            require(not target or target in ("main", MAIN), "target")
        else:
            require(ref == MAIN and reason in (*CI, "Manual"), "unsupported trigger")
    require(not git("status", "--porcelain", "--untracked-files=no"), "tracked files changed")
    return commit


def payload(commit):
    rows = git("ls-tree", "-r", commit, "--", *ALLOW).decode().splitlines()
    require(len(rows) == len(ALLOW) and all(x.startswith("100644 blob ") for x in rows),
            "missing file or unsafe type")
    return {k: git("show", commit + ":" + k) for k in sorted(ALLOW)}


def manifest(commit, run, number, data, digest):
    return dict(schema=1, repository=REPO, branch=MAIN, commit=commit,
                ciId=run, definition=12, buildNumber=number, zipSha256=digest,
                files={name: sha(content) for name, content in data.items()})


def pack(e, folder):
    commit = source(e)
    require(e["BUILD_REASON"] in CI and e["BUILD_SOURCEBRANCH"] == MAIN, "not CI main")
    data = payload(commit)
    folder.mkdir(parents=True, exist_ok=False)
    with zipfile.ZipFile(folder / "app.zip", "x") as z:
        for path, value in data.items():
            item = zipfile.ZipInfo(path, (1980, 1, 1, 0, 0, 0))
            item.external_attr = 0o100644 << 16
            z.writestr(item, value, compress_type=zipfile.ZIP_DEFLATED)
    result = manifest(commit, e["BUILD_BUILDID"], e["BUILD_BUILDNUMBER"], data,
                      sha((folder / "app.zip").read_bytes()))
    (folder / "manifest.json").write_text(json.dumps(result, indent=2), encoding="utf8")
    return result


def request(e):
    commit = source(e, cd=True)
    run = e["REQUEST_CI_ID"]
    require(re.fullmatch("[1-9][0-9]{0,12}", run), "CI run id")
    require(commit == e["REQUEST_SHA"] and
            re.fullmatch("[a-f0-9]{64}", e["REQUEST_DIGEST"]), "explicit inputs")
    return commit, run


def verify(e, folder, build, live):
    commit, run = request(e)
    require(live == commit, "stale main")
    require(build["status"] == "completed" and build["result"] == "succeeded" and
            build["reason"] in ("individualCI", "batchedCI"), "CI result or reason")
    require(build["definition"]["id"] == 12 and str(build["id"]) == run and
            build["project"]["id"].lower() == PROJECT and
            build["repository"]["type"] == "GitHub" and
            build["repository"]["id"].lower() == REPO and
            (build["repository"].get("name") or REPO).lower() == REPO and
            build["sourceBranch"] == MAIN and build["sourceVersion"] == commit,
            "build provenance")
    require({p.name for p in folder.iterdir()} == {"app.zip", "manifest.json"} and
            all(p.is_file() and not p.is_symlink() for p in folder.iterdir()), "artifact layout")
    path = folder / "app.zip"
    digest = sha(path.read_bytes())
    require(e["REQUEST_DIGEST"] == digest, "pinned digest")
    data = payload(commit)
    result = manifest(commit, run, build["buildNumber"], data, digest)
    require(json.loads((folder / "manifest.json").read_text(encoding="utf8")) == result,
            "manifest")
    with zipfile.ZipFile(path) as z:
        require(z.namelist() == list(data), "entry list")
        for i in z.infolist():
            require(i.external_attr >> 16 == 0o100644 and
                    i.file_size == len(data[i.filename]) and
                    z.read(i) == data[i.filename], "unexpected ZIP content")
    return result


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ValueError("unexpected redirect")


def inspect_live(e, folder):
    _, run = request(e)
    url = ("https://dev.azure.com/rainbow-engine/" + PROJECT +
           "/_apis/build/builds/" + run + "?api-version=7.1")
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + e["READ_BUILD_TOKEN"]})
    with urllib.request.build_opener(NoRedirect).open(req, timeout=20) as response:
        build = json.load(response)
    tip = git("ls-remote", "--exit-code", "https://github.com/" + REPO + ".git", MAIN)
    return verify(e, folder, build, tip.decode().split()[0])


if __name__ == "__main__":
    env = os.environ
    mode = sys.argv[1]
    if mode == "source":
        print("Checked", env["BUILD_SOURCEBRANCH"], source(env))
    else:
        outcome = {"verify": inspect_live, "pack": pack}[mode](env, Path(sys.argv[2]))
        print(json.dumps({k: v for k, v in outcome.items() if k != "files"}))
