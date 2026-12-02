import csv
import re
import unittest
from pathlib import Path

import yaml


WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
DIGEST = r"sha256:[0-9a-f]{64}"
OWNED_IMAGE = re.compile(rf"ghcr\.io/onesyue/[a-z0-9._/-]+(?::[\w.-]+)?@{DIGEST}")


def driver_images(action):
    options = action.get("with", {}).get("driver-opts", "")
    images = []
    for row in csv.reader(options.splitlines(), skipinitialspace=True):
        for option in row:
            key, _, value = option.strip().partition("=")
            key = key.strip()
            if key == "image":
                images.append(value.strip())
            elif "${{" in key:
                raise AssertionError(f"Cannot verify dynamic driver-opts: {option}")
    return images


class BuildKitMirrorPolicy(unittest.TestCase):
    def test_driver_images_are_digest_pinned_in_onesyue_ghcr(self):
        for workflow in sorted(WORKFLOWS.iterdir()):
            if workflow.suffix not in {".yml", ".yaml"}:
                continue
            jobs = yaml.safe_load(workflow.read_text())["jobs"]
            for name, job in jobs.items():
                for action in [job, *job.get("steps", [])]:
                    with self.subTest(workflow=workflow.name, job=name, step=action.get("name")):
                        for image in driver_images(action):
                            self.assertIsNotNone(OWNED_IMAGE.fullmatch(image), image)

    def test_build_and_publish_use_the_index_copied_by_the_mirror(self):
        mirror = yaml.safe_load((WORKFLOWS / "mirror-buildkit.yml").read_text())["jobs"]["mirror"]
        source = mirror["env"]["SOURCE_IMAGE"]
        target = mirror["env"]["TARGET_IMAGE"]
        self.assertRegex(source, rf"^mirror\.gcr\.io/moby/buildkit@{DIGEST}$")
        self.assertEqual(target, "ghcr.io/onesyue/buildkit:buildx-stable-1")
        self.assertIn(
            'docker buildx imagetools create --tag "$TARGET_IMAGE" "$SOURCE_IMAGE"',
            [step.get("run", "").strip() for step in mirror["steps"]],
        )

        expected = target + "@" + source.split("@")[1]
        jobs = yaml.safe_load((WORKFLOWS / "build.yml").read_text())["jobs"]
        for name in ("build", "publish"):
            with self.subTest(job=name):
                builders = [
                    step for step in jobs[name]["steps"]
                    if step.get("uses", "").startswith("docker/setup-buildx-action@")
                ]
                self.assertEqual(len(builders), 1)
                self.assertEqual(driver_images(builders[0]), [expected])
