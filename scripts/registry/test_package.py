"""Exercise pinned Git reads and actual Registry ZIPs without publishing anything."""

import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import yaml

import package


class RegistryPackageTests(unittest.TestCase):
    def test_recipes_include_only_indexed_docs_from_git(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for app, members in package.FILES.items():
                for member in ("app.yaml", *members):
                    path = Path("apps") / (member if "/" in member else f"{app}/{member}")
                    (root / path).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(package.ROOT / path, root / path)
            docs = Path("apps/github-use/docs")
            (root / docs).mkdir()
            for name in ("index.yaml", "getting-started.md", "resolve-commit.md"):
                shutil.copyfile(package.ROOT / docs / name, root / docs / name)
            (root / docs / "draft.md").write_text("private notes")
            # Even a recipe sharing runtime files must resolve docs in its own tree.
            app = root / "apps/model-use"
            manifest = json.loads((app / "app.yaml").read_bytes())
            manifest["docs"] = {"index": "docs/en/index.yaml"}
            (app / "app.yaml").write_text(json.dumps(manifest))
            section = app / "docs/en"
            section.mkdir(parents=True)
            (section / "index.yaml").write_text("documents: [{id: intro, title: Intro, file: usage.txt}]")
            (section / "usage.txt").write_text("reviewed")
            out = root / "out"
            with patch.object(package, "ROOT", root):
                git = package.git
                git("init", "-q", "--object-format=sha1")
                git("-c", "core.autocrlf=false", "add", "apps")
                tree = git("write-tree").decode().strip()
                (section / "usage.txt").write_text("local edit")

                def pinned(*args):
                    if args == ("rev-parse", "HEAD"):
                        return tree.encode()
                    if args == ("show", "-s", "--format=%ct", tree):
                        return b"1798675200"
                    return git(*args)

                with patch.object(package, "git", pinned):
                    package.build(out, tree, 1)
                with self.assertRaises(ValueError):
                    package.read(tree, "model-use", "model-use/docs/en/usage.txt", 2)
                with self.assertRaises(ValueError):
                    package.read(tree, "model-use", "model-use/docs/en/*.txt")

            entries = json.loads((out / "manifest.json").read_bytes())["releases"]
            self.assertCountEqual(
                [(row["manifest"]["name"], row["manifest"]["platform"]) for row in entries],
                [(name, platform) for name in package.FILES
                 for platform in package.PLATFORMS.get(name, ("linux", "windows"))],
            )
            for row in entries:
                with ZipFile(out / row["path"]) as archive:
                    spec = json.loads(archive.read("app.yaml"))
                    app = spec["app"]["code"]
                    paths = {name for name in archive.namelist() if name.startswith("docs/")}
                    if app == "github-use":
                        self.assertEqual(paths, {"docs/index.yaml", "docs/getting-started.md", "docs/resolve-commit.md"})
                        index = yaml.safe_load(archive.read(spec["docs"]["index"]))
                        intro, doc = index["documents"]
                        self.assertEqual(intro["id"], "getting-started")
                        self.assertNotIn("actions", intro)
                        self.assertNotIn(b"resolve", archive.read("docs/" + intro["file"]))
                        self.assertEqual(doc["id"], "resolve-commit")
                        self.assertEqual(set(doc["actions"]), {"inspect", "resolve"})
                        self.assertIn(b"resolve", archive.read("docs/" + doc["file"]))
                        self.assertNotIn("docs", spec["actions"])
                    elif app == "model-use":
                        self.assertEqual(paths, {"docs/en/index.yaml", "docs/en/usage.txt"})
                        self.assertEqual(archive.read("docs/en/usage.txt"), b"reviewed")
                    else:
                        self.assertFalse(paths)

    def test_reject_unsafe_or_unlisted_inputs(self):
        for path in ("../outside.md", "/root.md", "a//b.md", "a/./b.md", r"d\body.md",
                     "https://example.test/body.md", "config.yaml", "C:/outside.md"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                package.relative_path(path, (".md", ".txt"))
        with self.assertRaises(ValueError):
            package.documentation("", "github-use", {"docs": {"index": "other/index.yaml"}})
        with patch.object(package, "git", return_value=b"120000 blob abc 17\tapps/github-use/docs/item.md\0"):
            with self.assertRaises(ValueError):
                package.read("", "github-use", "github-use/docs/item.md")
