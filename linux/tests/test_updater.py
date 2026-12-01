"""Tests for the GitHub Releases version manager and updater."""

from __future__ import annotations

import unittest

from devnet.updater import (
    ReleaseAsset,
    ReleaseInfo,
    is_newer,
    parse_version,
    select_linux_asset,
)


class VersionComparisonTest(unittest.TestCase):
    def test_parse_version_handles_prefix_and_suffixes(self) -> None:
        self.assertEqual(parse_version("v1.3.0"), (1, 3, 0))
        self.assertEqual(parse_version("1.4"), (1, 4, 0))
        self.assertEqual(parse_version("V2.10.3-beta.1"), (2, 10, 3))

    def test_is_newer(self) -> None:
        self.assertTrue(is_newer("v1.3.1", "1.3.0"))
        self.assertTrue(is_newer("1.4.0", "1.3.9"))
        self.assertTrue(is_newer("2.0.0", "1.99.99"))
        self.assertFalse(is_newer("1.3.0", "1.3.0"))
        self.assertFalse(is_newer("v1.2.9", "1.3.0"))


class ReleaseParsingTest(unittest.TestCase):
    def test_from_github_extracts_assets(self) -> None:
        payload = {
            "tag_name": "v1.4.0",
            "html_url": "https://github.com/SajjadMohabati/DevNet/releases/tag/v1.4.0",
            "body": "Faster updates",
            "assets": [
                {
                    "name": "DevNet-1.4.0.dmg",
                    "browser_download_url": "https://github.com/SajjadMohabati/DevNet/releases/download/v1.4.0/DevNet-1.4.0.dmg",
                    "size": 123456,
                },
                {
                    "name": "devnet_1.4.0_all.deb",
                    "browser_download_url": "https://github.com/SajjadMohabati/DevNet/releases/download/v1.4.0/devnet_1.4.0_all.deb",
                    "size": 654321,
                },
                {
                    "name": "devnet-1.4.0-1.noarch.rpm",
                    "browser_download_url": "https://github.com/SajjadMohabati/DevNet/releases/download/v1.4.0/devnet-1.4.0-1.noarch.rpm",
                    "size": 654000,
                },
            ],
        }
        info = ReleaseInfo.from_github(payload)
        self.assertIsNotNone(info)
        assert info is not None
        self.assertEqual(info.version, "1.4.0")
        self.assertEqual(info.tag, "v1.4.0")
        deb = select_linux_asset(info, kind="deb")
        self.assertIsNotNone(deb)
        assert deb is not None
        self.assertEqual(deb.name, "devnet_1.4.0_all.deb")
        rpm = select_linux_asset(info, kind="rpm")
        self.assertIsNotNone(rpm)
        assert rpm is not None
        self.assertEqual(rpm.name, "devnet-1.4.0-1.noarch.rpm")

    def test_ignores_non_https_assets(self) -> None:
        info = ReleaseInfo.from_github(
            {
                "tag_name": "v1.4.0",
                "assets": [
                    {
                        "name": "devnet_1.4.0_all.deb",
                        "browser_download_url": "http://insecure.example/devnet.deb",
                    }
                ],
            }
        )
        assert info is not None
        self.assertEqual(info.assets, [])
        self.assertIsNone(select_linux_asset(info, kind="deb"))


if __name__ == "__main__":
    unittest.main()
