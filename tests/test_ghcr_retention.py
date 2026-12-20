"""Retention contract for scripts/ghcr-retention.py against an in-memory GHCR."""
import importlib.util
import io
import json
import re
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ghcr-retention.py"
NOW = datetime(2026, 12, 3, 0, 0, tzinfo=timezone.utc)
OWNER, REPO = "onesyue", "onesyue/yueto-ci"
TOKEN = "ghs_FAKE_TOKEN_VALUE"
TOOLCHAIN, LOCALE = "yueops-ci-toolchain", "yueops-locale-consumer"


def load():
    spec = importlib.util.spec_from_file_location("ghcr_retention_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def digest(n):
    return f"sha256:{n:064x}"


def ago(days):
    return (NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def version(vid, days, tags=(), name=None):
    return {"id": vid, "name": name or digest(vid), "created_at": ago(days), "updated_at": ago(days),
            "metadata": {"package_type": "container", "container": {"tags": list(tags)}}}


class FakeGhcr:
    def __init__(self, packages=None, manifests=None, linked=REPO):
        self.packages = {TOOLCHAIN: [], LOCALE: []} if packages is None else packages
        self.manifests = manifests or {}
        self.linked = linked
        self.calls, self.canned = [], {}
        self.sticky = set()      # ids whose DELETE answers 204 but does not remove them
        self.collateral = {}     # id -> id also removed (a buggy server)
        self.lag = False         # listing keeps showing the first deleted id once

    def ids(self, package):
        return {v["id"] for v in self.packages[package]}

    def reply(self, status, body=None):
        return status, {}, json.dumps(body).encode() if body is not None else b""

    def __call__(self, method, url, headers):
        parsed, query = urlparse(url), parse_qs(urlparse(url).query)
        host, path = parsed.netloc, parsed.path
        self.calls.append((method, host, path, headers.get("Authorization", "")))
        if self.canned.get((method, path)):
            return self.canned[(method, path)].pop(0)
        if host == "ghcr.io":
            return self.registry(method, path, headers)
        assert host == "api.github.com", host
        if path == f"/users/{OWNER}":
            return self.reply(200, {"type": "User"})
        prefix = f"/users/{OWNER}/packages/container/"
        if not path.startswith(prefix):
            return self.reply(404, {"message": "unrouted"})
        package, _, rest = path[len(prefix):].partition("/")
        assert package in self.packages or package == "yueops", f"unexpected package {package}"
        if package not in self.packages:
            return self.reply(404, {"message": "Package not found."})
        if not rest:
            return self.reply(200, {"name": package, "repository": {"full_name": self.linked} if self.linked else None})
        if rest == "versions" and method == "GET":
            per, page = int(query["per_page"][0]), int(query["page"][0])
            return self.reply(200, self.packages[package][(page - 1) * per:page * per])
        vid = int(rest.split("/")[1])
        found = [v for v in self.packages[package] if v["id"] == vid]
        if method == "GET":
            return self.reply(200, found[0]) if found else self.reply(404, {"message": "Not Found"})
        if method == "DELETE":
            if not found:
                return self.reply(404, {"message": "Not Found"})
            if vid not in self.sticky:
                gone = {vid, self.collateral.get(vid)}
                self.packages[package] = [v for v in self.packages[package] if v["id"] not in gone]
            return self.reply(204)
        return self.reply(404)

    def registry(self, method, path, headers):
        if path == "/token":
            assert headers["Authorization"].startswith("Basic ")
            return self.reply(200, {"token": "registry-token"})
        _, _, owner, package, _, ref = path.split("/", 5)
        assert (owner, headers["Authorization"]) == (OWNER, "Bearer registry-token")
        manifest = self.manifests.get(ref)
        return self.reply(200, manifest) if manifest else self.reply(404, {"errors": []})


INDEX_MEDIA = "application/vnd.oci.image.index.v1+json"


def index(*children, nested=()):
    """Index manifest; digests listed in ``nested`` are themselves indexes."""
    return {"mediaType": INDEX_MEDIA, "manifests": [
        {"digest": d, "mediaType": INDEX_MEDIA if d in nested else "application/vnd.oci.image.manifest.v1+json"}
        for d in children]}


class Harness:
    def __init__(self, fake, **env):
        self.fake, self.sleeps = fake, []
        self.env = {"GITHUB_TOKEN": TOKEN, "GITHUB_REPOSITORY": REPO, "GITHUB_ACTOR": "github-actions[bot]", **env}

    def main(self, *argv, module=None):
        module, out = module or load(), io.StringIO()
        with redirect_stdout(out):
            code = module.main(list(argv), env=self.env, transport=self.fake, sleep=self.sleeps.append, now=NOW)
        return code, out.getvalue()


def deletes(fake):
    return [path.rsplit("/", 1)[1] for method, _, path, _ in fake.calls if method == "DELETE"]


class GhcrRetention(unittest.TestCase):
    def test_summary_redacts_versions_packages_and_invalid_arguments(self):
        items = [version(654321, 60)]
        fake = FakeGhcr({TOOLCHAIN: items})
        harness = Harness(fake)
        args = ("--summary", "json", "--package", TOOLCHAIN)
        snapshot = {"now": ago(0), "packages": {TOOLCHAIN: {"versions": items}}}
        with patch("sys.stdin", io.StringIO(json.dumps(snapshot))):
            code, offline = harness.main(*args, "--json")
        self.assertEqual(code, 0)
        self.assertFalse(fake.calls)
        code, preview = harness.main(*args, "--dry-run")
        self.assertEqual(code, 0)
        self.assertFalse(deletes(fake))
        code, actual = harness.main(*args)
        self.assertEqual(code, 0)
        self.assertEqual(deletes(fake), ["654321"])
        for raw in (offline, preview, actual):
            self.assertEqual(len(raw.splitlines()), 1)
            obj = json.loads(raw)
            self.assertTrue(obj["ok"])
            self.assertEqual(obj["would_delete" if obj["dry_run"] else "deleted"], 1)
            for private in (REPO, TOKEN, TOOLCHAIN, "654321", digest(654321), ago(0)):
                self.assertNotIn(private, raw)
        with redirect_stderr(io.StringIO()) as err:
            code, out = harness.main("--summary", "json", "--package", TOKEN)
        self.assertEqual((code, err.getvalue()), (2, ""))
        self.assertEqual(json.loads(out), {"ok": False, "reason": "configuration"})

    def test_bad_version_pages_including_second_page_block_deletion(self):
        path = f"/users/{OWNER}/packages/container/{TOOLCHAIN}/versions"
        first = [version(i, 60) for i in range(1, 101)]
        for body in (b"", b"null", b"{", b"{}", b"[null]", b"[{}]", b'[{"id":false}]',
                     b'[{"id":0}]', b'[{"id":"2"}]', b'[{"id":1}]'):
            with self.subTest(body=body):
                fake = FakeGhcr({TOOLCHAIN: first})
                fake.canned[("GET", path)] = [fake.reply(200, first), (200, {}, body)]
                code, out = Harness(fake).main("--summary", "json", "--package", TOOLCHAIN)
                self.assertEqual((code, json.loads(out)["errors"]), (1, 1))
                self.assertFalse(deletes(fake))
        fake = FakeGhcr()
        code, out = Harness(fake).main("--summary", "json")
        self.assertEqual((code, json.loads(out)["deleted"]), (0, 0))

    def test_corrupt_verification_page_cannot_prove_deletion(self):
        items = [version(1, 90)]
        fake = FakeGhcr({TOOLCHAIN: items})
        path = f"/users/{OWNER}/packages/container/{TOOLCHAIN}/versions"
        fake.canned[("GET", path)] = [fake.reply(200, items), (200, {}, b"")]
        code, out = Harness(fake).main("--summary", "json", "--package", TOOLCHAIN)
        self.assertEqual((code, json.loads(out)["deleted"], json.loads(out)["errors"]), (1, 1, 1))

    def test_malformed_protection_responses_never_expose_or_delete_children(self):
        package = f"/users/{OWNER}/packages/container/{TOOLCHAIN}"
        manifest = f"/v2/{OWNER}/{TOOLCHAIN}/manifests/{digest(1)}"
        for path, body in ((f"/users/{OWNER}", []), (package, {"repository": TOKEN}),
                           ("/token", {}), ("/token", {"token": [TOKEN]}), ("/token", {"token": "异常"}),
                           (manifest, None), (manifest, []), (manifest, {}), (manifest, {"message": TOKEN}),
                           (manifest, {"config": None}), (manifest, {"manifests": [{"digest": digest(2)}]})):
            with self.subTest(path=path, body=body):
                fake = FakeGhcr({TOOLCHAIN: [version(1, 60, ["release"]), version(2, 60)]})
                fake.canned[("GET", path)] = [fake.reply(200, body)]
                code, out = Harness(fake).main("--package", TOOLCHAIN, "--summary", "json")
                self.assertEqual((code, json.loads(out)["errors"]), (1, 1))
                self.assertNotIn(TOKEN, out)
                self.assertFalse(deletes(fake))

    def test_json_protects_manifest_children_offline(self):
        fake = FakeGhcr()
        harness = Harness(fake, GITHUB_TOKEN="")
        versions = [version(4, 90), version(1, 90, ["release"]), version(2, 90),
                    {**version(3, 90), "updated_at": "invalid"}, version(5, 7)]
        package = {"versions": versions, "manifests": {digest(1): index(digest(2))}}
        snapshot = {"now": ago(0), "packages": {TOOLCHAIN: package}}

        def render():
            with patch("sys.stdin", io.StringIO(json.dumps(snapshot))):
                return harness.main("--json", "--package", TOOLCHAIN)

        code, raw = render()
        self.assertEqual(code, 0, raw)
        versions.reverse()
        self.assertEqual(render(), (code, raw))
        plan = json.loads(raw)
        self.assertTrue(plan["dry_run"])
        result = plan["packages"][TOOLCHAIN]
        self.assertEqual((result["kept"], result["would_delete"]), (4, 1))
        self.assertEqual([d["reason"] for d in result["decisions"]],
                         ["tagged", "child-of-kept-manifest", "no-timestamp", "expired", "young"])
        package["manifests"].clear()
        self.assertEqual(render(), (1, ""))
        package["manifests"][digest(1)] = {"mediaType": INDEX_MEDIA}
        self.assertEqual(render(), (1, ""))
        self.assertFalse(fake.calls)

    def test_json_empty_and_invalid_packages(self):
        fake = FakeGhcr()
        for raw in ("", '{"packages":{"other":{}}}', '{"packages":[]}', '{"now":"2024-01-01"}'):
            with self.subTest(raw=raw), patch("sys.stdin", io.StringIO(raw)):
                code, out = Harness(fake).main("--json")
                if not raw:
                    self.assertEqual(code, 0)
                    self.assertEqual(json.loads(out)["packages"][TOOLCHAIN]["would_delete"], 0)
                else:
                    self.assertEqual((code, out), (2, ""))
        self.assertFalse(fake.calls)

    def test_old_untagged_deleted_everything_else_kept(self):
        fake = FakeGhcr({TOOLCHAIN: [
            version(1, 30, tags=["abc123"]), version(2, 400, tags=["old-but-tagged"]), version(3, 30),
            version(4, 8), version(5, 6), version(6, 0), version(7, 30, name=digest(7))],
            LOCALE: [version(11, 30), version(12, 2, tags=["x"])]})
        code, out = Harness(fake).main()
        self.assertEqual(code, 0, out)
        self.assertEqual(fake.ids(TOOLCHAIN), {1, 2, 5, 6})
        self.assertEqual(fake.ids(LOCALE), {12})
        self.assertIn("version_count", out)

    def test_keep_digests_are_not_deleted(self):
        fake = FakeGhcr({TOOLCHAIN: [version(1, 60), version(2, 60), version(3, 60)], LOCALE: []})
        kept = f"{digest(1)}, {digest(3).removeprefix('sha256:').upper()}"
        code, out = Harness(fake, KEEP_DIGESTS=kept).main()
        self.assertEqual(code, 0, out)
        self.assertEqual(fake.ids(TOOLCHAIN), {1, 3})

    def test_untagged_children_of_a_kept_multiarch_index_are_protected(self):
        child_a, child_b, orphan = digest(21), digest(22), digest(23)
        fake = FakeGhcr(
            {TOOLCHAIN: [version(20, 60, tags=["sha"]), version(21, 60), version(22, 60), version(23, 60)],
             LOCALE: []},
            manifests={digest(20): index(child_a, child_b)})
        code, out = Harness(fake).main()
        self.assertEqual(code, 0, out)
        self.assertEqual(fake.ids(TOOLCHAIN), {20, 21, 22})
        self.assertNotIn(orphan, out)
        self.assertEqual(deletes(fake), ["23"])

    def test_nested_index_children_and_keep_digest_children_are_protected(self):
        fake = FakeGhcr(
            {TOOLCHAIN: [version(30, 60, tags=["t"]), version(31, 60), version(32, 60), version(33, 60),
                         version(34, 60)], LOCALE: []},
            manifests={digest(30): index(digest(31), nested=(digest(31),)), digest(31): index(digest(32)),
                       digest(33): index(digest(34))})
        code, out = Harness(fake, KEEP_DIGESTS=digest(33)).main()
        self.assertEqual(code, 0, out)
        self.assertEqual(fake.ids(TOOLCHAIN), {30, 31, 32, 33, 34})

    def test_unreadable_manifest_fails_closed(self):
        fake = FakeGhcr({TOOLCHAIN: [version(1, 60, tags=["t"]), version(2, 60)], LOCALE: []})
        fake.canned[("GET", f"/v2/{OWNER}/{TOOLCHAIN}/manifests/{digest(1)}")] = [(401, {}, b"{}")]
        code, out = Harness(fake).main()
        self.assertEqual(code, 1, out)
        self.assertEqual(fake.ids(TOOLCHAIN), {1, 2})

    def test_only_the_two_linked_packages_are_ever_addressed(self):
        fake = FakeGhcr({TOOLCHAIN: [version(1, 60)], LOCALE: [version(2, 60)]})
        code, out = Harness(fake).main()
        self.assertEqual(code, 0, out)
        touched = {path.split("/")[5] for _, host, path, _ in fake.calls
                   if host == "api.github.com" and path.startswith(f"/users/{OWNER}/packages")}
        self.assertEqual(touched, {TOOLCHAIN, LOCALE})
        for bad in ("yueops", "yueboard", "yue-node", "../yueops"):
            with self.subTest(package=bad):
                before = len(fake.calls)
                code, _ = Harness(fake).main("--package", bad)
                self.assertEqual(code, 2)
                self.assertEqual(len(fake.calls), before)

    def test_package_not_linked_to_this_repo_is_refused(self):
        for linked in ("onesyue/yueops", None):
            with self.subTest(linked=linked):
                fake = FakeGhcr({TOOLCHAIN: [version(1, 60)], LOCALE: []}, linked=linked)
                code, out = Harness(fake).main("--package", TOOLCHAIN)
                self.assertEqual(code, 1, out)
                self.assertEqual(deletes(fake), [])

    def test_inaccessible_package_404_is_an_error_not_a_crash(self):
        fake = FakeGhcr({TOOLCHAIN: [version(1, 60)], LOCALE: [version(2, 60)]})
        fake.canned[("GET", f"/users/{OWNER}/packages/container/{TOOLCHAIN}")] = [(404, {}, b'{"message":"Not Found"}')]
        code, out = Harness(fake).main()
        self.assertEqual(code, 1, out)
        self.assertEqual(fake.ids(TOOLCHAIN), {1})
        self.assertEqual(fake.ids(LOCALE), set(), "the second package is still processed")

    def test_readback_is_sampled_every_20_deletes_plus_the_last(self):
        fake = FakeGhcr({TOOLCHAIN: [version(i, 30) for i in range(1, 46)], LOCALE: []})
        code, out = Harness(fake).main("--package", TOOLCHAIN)
        self.assertEqual(code, 0, out)
        self.assertEqual(fake.ids(TOOLCHAIN), set())
        readbacks = [p for m, h, p, _ in fake.calls if m == "GET" and "/versions/" in p]
        self.assertEqual(readbacks, [f"/users/{OWNER}/packages/container/{TOOLCHAIN}/versions/{i}"
                                     for i in (20, 40, 45)])
        self.assertIn("version_count before=45 after=0 expected=0", out)

    def test_readback_each_delete_when_requested(self):
        fake = FakeGhcr({TOOLCHAIN: [version(i, 30) for i in range(1, 6)], LOCALE: []})
        Harness(fake).main("--package", TOOLCHAIN, "--readback-every", "1")
        self.assertEqual(len([1 for m, _, p, _ in fake.calls if m == "GET" and "/versions/" in p]), 5)

    def test_delete_that_does_not_take_effect_fails_the_readback(self):
        fake = FakeGhcr({TOOLCHAIN: [version(1, 30), version(2, 30)], LOCALE: []})
        fake.sticky = {2}
        code, out = Harness(fake).main("--package", TOOLCHAIN)
        self.assertEqual(code, 1, out)
        self.assertIn("still present after delete", out)
        self.assertIn("verification failed", out)

    def test_final_count_check_detects_collateral_deletion_of_a_kept_version(self):
        fake = FakeGhcr({TOOLCHAIN: [version(1, 30, tags=["keep-me"]), version(2, 30)], LOCALE: []})
        fake.collateral = {2: 1}
        code, out = Harness(fake).main("--package", TOOLCHAIN, "--readback-every", "50")
        self.assertEqual(code, 1, out)
        self.assertIn("lost=[1]", out)

    def test_version_without_metadata_is_kept(self):
        broken = {"id": 9, "name": digest(9), "created_at": ago(90), "updated_at": ago(90)}
        fake = FakeGhcr({TOOLCHAIN: [broken], LOCALE: []})
        code, out = Harness(fake).main("--package", TOOLCHAIN)
        self.assertEqual(code, 0, out)
        self.assertEqual(deletes(fake), [])

    def test_dry_run_deletes_nothing(self):
        fake = FakeGhcr({TOOLCHAIN: [version(1, 30)], LOCALE: []})
        code, out = Harness(fake).main("--dry-run", "--package", TOOLCHAIN)
        self.assertEqual(code, 0, out)
        self.assertIn("would delete", out)
        self.assertEqual(deletes(fake), [])

    def test_budget_bounds_deletions(self):
        fake = FakeGhcr({TOOLCHAIN: [version(i, 30) for i in range(1, 8)], LOCALE: []})
        code, out = Harness(fake).main("--package", TOOLCHAIN, "--max-deletes", "3")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(fake.ids(TOOLCHAIN)), 4)

    def test_pauses_precede_calls_token_stays_secret_and_registry_uses_its_own_credential(self):
        fake = FakeGhcr({TOOLCHAIN: [version(1, 30, tags=["t"]), version(2, 30)], LOCALE: []})
        harness = Harness(fake)
        code, out = harness.main("--package", TOOLCHAIN)
        self.assertEqual(code, 0, out)
        self.assertGreaterEqual(len(harness.sleeps), len(fake.calls))
        self.assertNotIn(TOKEN, out)
        api_auth = {a for _, h, _, a in fake.calls if h == "api.github.com"}
        self.assertEqual(api_auth, {f"Bearer {TOKEN}"})

    def test_rate_limit_stops_with_exit_3(self):
        fake = FakeGhcr({TOOLCHAIN: [version(1, 30), version(2, 30)], LOCALE: []})
        fake.canned[("DELETE", f"/users/{OWNER}/packages/container/{TOOLCHAIN}/versions/1")] = \
            [(429, {"Retry-After": "1"}, b"{}")] * 10
        code, out = Harness(fake).main("--package", TOOLCHAIN)
        self.assertEqual(code, 3, out)
        self.assertEqual(fake.ids(TOOLCHAIN), {1, 2})

    def test_malformed_keep_digests_abort_before_any_call(self):
        for bad in ("sha256:abc", "zz", "latest"):
            with self.subTest(bad=bad):
                fake = FakeGhcr()
                code, _ = Harness(fake, KEEP_DIGESTS=bad).main()
                self.assertEqual((code, fake.calls), (2, []))

    def test_prune_package_itself_rejects_a_package_outside_the_allowlist(self):
        module, fake = load(), FakeGhcr()
        client = module.Client(TOKEN, transport=fake, sleep=lambda _: None)
        with self.assertRaises(module.ConfigError):
            module.prune_package(client, None, f"/users/{OWNER}", "yueops", REPO, NOW, frozenset(), module.Result())
        self.assertEqual(fake.calls, [])

    def test_workflow_grants_only_the_narrow_token_scopes_and_no_pat(self):
        text = (ROOT / ".github/workflows/retention.yml").read_text()
        self.assertIn("      packages: write", text)
        self.assertIn("      actions: write", text)
        self.assertNotIn("YUETO_CI_PAT", text)
        self.assertEqual(set(re.findall(r"secrets\.(\w+)", text)), {"GITHUB_TOKEN"})
        self.assertEqual(set(re.findall(r"^\s+(\w+): (?:write|admin)$", text, re.M)), {"packages", "actions"})

    def test_the_script_really_executes_as_a_program(self):
        import subprocess
        result = subprocess.run([sys.executable, str(SCRIPT)], env={"PATH": "/usr/bin:/bin"}, text=True,
                                capture_output=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("GITHUB_TOKEN is required", result.stderr)


class MutationChecks(unittest.TestCase):
    def test_kept_digest_is_deleted_when_the_guard_is_removed(self):
        module = load()
        real = module.version_keep_reason
        module.version_keep_reason = lambda v, now, keep, protected: real(v, now, frozenset(), protected)
        fake = FakeGhcr({TOOLCHAIN: [version(1, 60)], LOCALE: []})
        Harness(fake, KEEP_DIGESTS=digest(1)).main("--package", TOOLCHAIN, module=module)
        self.assertEqual(fake.ids(TOOLCHAIN), set())

    def test_tagged_version_is_deleted_when_the_tag_guard_is_removed(self):
        module = load()
        module.version_tags = lambda v: []
        fake = FakeGhcr({TOOLCHAIN: [version(1, 60, tags=["t"])], LOCALE: []})
        Harness(fake).main("--package", TOOLCHAIN, module=module)
        self.assertEqual(fake.ids(TOOLCHAIN), set())

    def test_multiarch_child_is_deleted_when_child_protection_is_removed(self):
        module = load()
        module.protected_children = lambda registry, package, roots: set()
        fake = FakeGhcr({TOOLCHAIN: [version(20, 60, tags=["t"]), version(21, 60)], LOCALE: []},
                        manifests={digest(20): index(digest(21))})
        Harness(fake).main("--package", TOOLCHAIN, module=module)
        self.assertEqual(fake.ids(TOOLCHAIN), {20})

    def test_young_untagged_is_deleted_when_the_age_guard_is_removed(self):
        module = load()
        module.AGE_DAYS = -1
        fake = FakeGhcr({TOOLCHAIN: [version(1, 0)], LOCALE: []})
        Harness(fake).main("--package", TOOLCHAIN, module=module)
        self.assertEqual(fake.ids(TOOLCHAIN), set())

    def test_allowlist_removal_lets_a_service_package_through(self):
        module = load()
        module.PACKAGES = module.PACKAGES + ("yueops",)
        fake = FakeGhcr()
        code, _ = Harness(fake).main("--package", "yueops", module=module)
        self.assertNotEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
