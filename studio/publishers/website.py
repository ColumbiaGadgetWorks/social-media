"""Website news posts: one commit to the Hugo repo (Markdown + photos); Cloudflare deploys it.

Files follow the site's own conventions (see the website repo's README):
  content/news/<slug>.md        front matter: title, date, description, image, imageAlt
  assets/img/<slug>[-n].jpg     long edge 1600 px or less; Hugo makes WebP sizes
Extra photos go below the text with the site's {{< img >}} shortcode. The site doesn't
build future-dated posts, so the Studio commits at the scheduled time.

The website's default-branch ruleset only takes changes through pull requests whose required
checks pass, so the commit goes on a branch (studio/news-post-<post id>), the Studio opens a PR,
waits for the checks and squash-merges it. A retry picks up the post's open (or already merged) PR if there is one.
"""

from __future__ import annotations

import base64
import io
import json
import re
import time

import httpx
from PIL import Image, ImageOps

from ..db import settings
from ..media import abs_path
from ..models import ChannelVersion
from ..timeutil import to_local
from .bluesky import PublishError

API = "https://api.github.com"
IMAGE_EDGE = 1600
CHECKS_TIMEOUT_S = 600  # how long to wait for the PR's checks before giving up (a retry resumes)
POLL_S = 10
FAILED = {"failure", "cancelled", "timed_out", "action_required", "startup_failure", "stale"}


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:60].rstrip("-") or "news"


def _yaml(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)  # a JSON string is a valid double-quoted YAML string


def description_from(body: str, limit: int = 155) -> str:
    text = re.sub(r"\{\{<.*?>\}\}", "", body)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"[*_`#>]", "", text)
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return cut.rstrip(",;:") + "…"


def _image_bytes(rel: str) -> bytes:
    with Image.open(abs_path(rel)) as raw:
        img = ImageOps.exif_transpose(raw).convert("RGB")
    img.thumbnail((IMAGE_EDGE, IMAGE_EDGE))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=85, optimize=True)
    return buf.getvalue()


def build_files(version: ChannelVersion, slug: str) -> dict[str, bytes]:
    """Path -> content for the commit."""
    post = version.post
    images = [m for m in post.media if m.kind == "image"][:6]
    files: dict[str, bytes] = {}
    names = []
    for i, m in enumerate(images):
        name = f"{slug}.jpg" if i == 0 else f"{slug}-{i + 1}.jpg"
        files[f"assets/img/{name}"] = _image_bytes(m.path)
        names.append((name, m.alt_text or m.description or ""))
    date = to_local(version.scheduled_at).isoformat(timespec="seconds")
    front = [
        "---",
        f"title: {_yaml(version.title.strip())}",
        f"date: {date}",
        f"description: {_yaml(description_from(version.body))}",
    ]
    if names:
        front += [f"image: {names[0][0]}", f"imageAlt: {_yaml(names[0][1])}"]
    front.append("---")
    body = version.body.strip()
    extra = "\n\n".join(f'{{{{< img src="{n}" alt={_yaml(alt)} >}}}}' for n, alt in names[1:])
    text = "\n".join(front) + "\n\n" + body + ("\n\n" + extra if extra else "") + "\n"
    files[f"content/news/{slug}.md"] = text.encode()
    return files


class WebsiteClient:
    def __init__(self, http: httpx.Client | None = None, sleep=time.sleep, monotonic=time.monotonic):
        s = settings()
        if not s.website_configured:
            raise PublishError("The website isn't configured (STUDIO_GITHUB_TOKEN)")
        self.repo, self.branch, self.site = s.website_repo, s.website_branch, s.website_url
        self.http = http or httpx.Client(timeout=60)
        self.sleep, self.monotonic = sleep, monotonic
        self.headers = {
            "Authorization": f"Bearer {s.github_token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _req(self, method: str, path: str, **kw) -> httpx.Response:
        r = self.http.request(method, f"{API}/repos/{self.repo}/{path}", headers=self.headers, **kw)
        if r.status_code >= 400 and r.status_code != 404:
            raise PublishError(f"GitHub {path.split('/')[0]} failed (HTTP {r.status_code}): {r.text[:200]}")
        return r

    def _free_slug(self, base: str) -> str:
        for n in range(1, 50):
            slug = base if n == 1 else f"{base}-{n}"
            r = self._req("GET", f"contents/content/news/{slug}.md", params={"ref": self.branch})
            if r.status_code == 404:
                return slug
        raise PublishError("couldn't find a free file name for this news post")

    def _last_pr(self, head_branch: str) -> dict | None:
        """The newest PR from this post's branch, open or closed."""
        owner = self.repo.split("/")[0]
        prs = self._req("GET", "pulls", params={"head": f"{owner}:{head_branch}", "base": self.branch, "state": "all"}).json()
        return prs[0] if prs else None

    def _slug_of(self, pr: dict) -> str:
        for f in self._req("GET", f"pulls/{pr['number']}/files").json():
            m = re.fullmatch(r"content/news/(.+)\.md", f["filename"])
            if m:
                return m.group(1)
        raise PublishError(f"PR #{pr['number']} has no news post in it: {pr['html_url']}")

    def _create_pr(self, version: ChannelVersion, head_branch: str) -> tuple[dict, str]:
        title = version.title.strip()
        slug = self._free_slug(slugify(title))
        files = build_files(version, slug)
        head = self._req("GET", f"git/ref/heads/{self.branch}").json()["object"]["sha"]
        base_tree = self._req("GET", f"git/commits/{head}").json()["tree"]["sha"]
        tree = []
        for path, content in files.items():
            blob = self._req("POST", "git/blobs", json={"content": base64.b64encode(content).decode(), "encoding": "base64"}).json()
            tree.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
        new_tree = self._req("POST", "git/trees", json={"base_tree": base_tree, "tree": tree}).json()["sha"]
        commit = self._req("POST", "git/commits", json={"message": self._message(version), "tree": new_tree, "parents": [head]}).json()["sha"]
        # A branch left from an earlier try without an open PR is stale: start it again from main.
        if self._req("GET", f"git/ref/heads/{head_branch}").status_code != 404:
            self._req("PATCH", f"git/refs/heads/{head_branch}", json={"sha": commit, "force": True})
        else:
            self._req("POST", "git/refs", json={"ref": f"refs/heads/{head_branch}", "sha": commit})
        body = (f"News post {version.post_id} from CGW Content Studio, approved by {self._approver(version)}.\n\n"
                "The Studio merges this PR itself once the required checks pass.")
        pr = self._req("POST", "pulls", json={"title": f"News: {title}", "head": head_branch, "base": self.branch, "body": body}).json()
        return pr, slug

    @staticmethod
    def _approver(version: ChannelVersion) -> str:
        return version.post.approved_by.label if version.post.approved_by else "approver"

    def _message(self, version: ChannelVersion) -> str:
        return (f"News: {version.title.strip()}\n\nPublished by CGW Content Studio "
                f"(post {version.post_id}, approved by {self._approver(version)}).")

    def _wait_and_merge(self, version: ChannelVersion, pr: dict) -> str:
        """Squash-merge the PR once its checks pass; returns the merge commit's sha."""
        number, link = pr["number"], pr["html_url"]
        deadline = self.monotonic() + CHECKS_TIMEOUT_S
        while True:
            sha = self._req("GET", f"pulls/{number}").json()["head"]["sha"]
            runs = self._req("GET", f"commits/{sha}/check-runs", params={"per_page": 100}).json().get("check_runs", [])
            bad = [r["name"] for r in runs if r.get("status") == "completed" and r.get("conclusion") in FAILED]
            if bad:
                raise PublishError(f"the website checks failed ({', '.join(sorted(set(bad)))}); see {link}")
            if runs and all(r.get("status") == "completed" for r in runs):
                r = self.http.request(
                    "PUT", f"{API}/repos/{self.repo}/pulls/{number}/merge", headers=self.headers,
                    json={"sha": sha, "merge_method": "squash", "commit_title": f"News: {version.title.strip()} (#{number})",
                          "commit_message": self._message(version).split("\n\n", 1)[1]},
                )
                if r.status_code == 200:
                    return r.json()["sha"]
                if r.status_code not in (405, 409):  # 405/409: GitHub isn't ready to merge yet (e.g. a required check hasn't reported)
                    raise PublishError(f"GitHub merge failed (HTTP {r.status_code}): {r.text[:200]}; see {link}")
            if self.monotonic() >= deadline:
                raise PublishError(f"the website checks didn't pass within {CHECKS_TIMEOUT_S // 60} minutes; "
                                   f"retrying picks up {link}")
            self.sleep(POLL_S)

    def publish(self, version: ChannelVersion) -> tuple[str, str]:
        if not version.title.strip():
            raise PublishError("website posts need a title")
        head_branch = f"studio/news-post-{version.post_id}"
        pr = self._last_pr(head_branch)
        if pr and pr.get("merged_at"):  # merged by an earlier try that didn't get to record it
            return f"{self.site}/news/{self._slug_of(pr)}/", pr["merge_commit_sha"]
        if pr and pr["state"] == "open":
            slug = self._slug_of(pr)
        else:
            pr, slug = self._create_pr(version, head_branch)
        commit = self._wait_and_merge(version, pr)
        try:
            self._req("DELETE", f"git/refs/heads/{head_branch}")
        except PublishError:
            pass  # already deleted (the repo deletes merged branches)
        return f"{self.site}/news/{slug}/", commit
