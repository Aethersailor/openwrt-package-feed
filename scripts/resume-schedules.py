"""Resume this feed's scheduled workflows if GitHub paused them for inactivity."""

import json
import subprocess


WORKFLOWS = "repos/Aethersailor/openwrt-package-feed/actions/workflows"
SCHEDULED = {".github/workflows/" + name for name in (
    "publish-feed.yml", "build-fm350.yml", "build-owut.yml",
)}


def main():
    response = subprocess.check_output(["gh", "api", WORKFLOWS], text=True)
    for workflow in json.loads(response)["workflows"]:
        if workflow["path"] in SCHEDULED and workflow["state"] == "disabled_inactivity":
            subprocess.run(["gh", "api", "--method", "PUT",
                            f"{WORKFLOWS}/{workflow['id']}/enable"], check=True)
            print(f"Re-enabled {workflow['path']}")


if __name__ == "__main__":
    main()
