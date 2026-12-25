import hashlib
import json
import tempfile
import unittest
import zipfile
from copy import deepcopy
from pathlib import Path

from chart.tools.build_bundle import (
    build_bundle,
    build_release,
    compatible_rules,
    calculation_version_floor,
    read_rules,
    validate_calculation,
    validate_details,
)


class BuildChartBundleTest(unittest.TestCase):
    def setUp(self) -> None:
        self.chart_dir = Path(__file__).resolve().parents[1]

    def test_source_rules_are_valid(self) -> None:
        rules = read_rules(self.chart_dir)

        self.assertEqual(
            [
                "official.adaptive-icon",
                "official.flutter",
                "official.itgsa",
                "official.live-update-notification",
                "official.mta",
                "official.predictive-back-gesture",
                "official.reactivex",
            ],
            [rule["id"] for rule in rules],
        )

    def test_bundle_is_deterministic_and_contains_only_expected_files(self) -> None:
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            first_manifest = build_bundle(self.chart_dir, Path(first), 1, minimum_app_version_code=2981)
            second_manifest = build_bundle(self.chart_dir, Path(second), 1, minimum_app_version_code=2981)

            self.assertEqual(first_manifest, second_manifest)
            with zipfile.ZipFile(Path(first) / "chart.bundle") as archive:
                self.assertEqual(
                    [
                        "catalog.json",
                        "icons/adaptive-icon.svg",
                        "icons/flutter.svg",
                        "icons/itgsa.svg",
                        "icons/live-update-notification.svg",
                        "icons/mta.svg",
                        "icons/predictive-back-gesture.svg",
                        "icons/reactivex.svg",
                    ],
                    archive.namelist(),
                )
                catalog = json.loads(archive.read("catalog.json"))
            self.assertEqual(1, catalog["schemaVersion"])
            self.assertEqual(7, len(catalog["definitions"]))
            self.assertTrue(
                all("releaseChannel" not in rule for rule in catalog["definitions"])
            )

    def test_release_preserves_shared_facets_and_only_referenced_icons(self) -> None:
        full = read_rules(self.chart_dir)
        legacy = [rule for rule in full if rule["id"] not in {
            "official.adaptive-icon", "official.live-update-notification"
        }]
        with tempfile.TemporaryDirectory() as output:
            build_release(self.chart_dir, Path(output), 23, "preview")
            for name, version, expected in [("v1", 2729, legacy), ("v2", 2981, full)]:
                folder = Path(output) / name
                manifest = json.loads((folder / "manifest.json").read_bytes())
                data = (folder / "chart.bundle").read_bytes()
                self.assertEqual(version, manifest["minimumAppVersionCode"])
                self.assertEqual(23, manifest["bundleVersion"])
                self.assertEqual(len(data), manifest["bundleSize"])
                self.assertEqual(hashlib.sha256(data).hexdigest(), manifest["bundleSha256"])
                with zipfile.ZipFile(folder / "chart.bundle") as archive:
                    self.assertEqual({"catalog.json"} | {r["icon"]["asset"] for r in expected},
                                     set(archive.namelist()))
                    self.assertEqual(expected, json.loads(archive.read("catalog.json"))["definitions"])

    def test_filter_never_weakens_conditions_or_mutates_full_rules(self) -> None:
        rules = {r["id"]: r for r in read_rules(self.chart_dir)}
        facets = rules["official.itgsa"]
        items = facets["calculation"]["facets"]["items"]
        supported = deepcopy(items[0])
        predicate = rules["official.flutter"]
        nested = {"any": [supported["condition"], {"not": {"evidence": "requested_permission"}}]}
        items[0]["condition"] = nested
        predicate["calculation"]["predicate"] = {"condition": nested}
        source = [predicate, facets]
        original = deepcopy(source)
        filtered = compatible_rules(source, 2955)
        self.assertEqual(1, len(filtered))
        self.assertEqual(items[1:], filtered[0]["calculation"]["facets"]["items"])
        self.assertEqual(original, source)
        self.assertEqual(original, compatible_rules(source, 2981))
        del items[1:]
        with self.assertRaisesRegex(ValueError, "No compatible"):
            compatible_rules(source, 2955)

    def test_stable_release_omits_preview_rules_from_both_bundles(self) -> None:
        with tempfile.TemporaryDirectory() as output:
            build_release(self.chart_dir, Path(output), 23, "stable")
            for name in ("v1", "v2"):
                with zipfile.ZipFile(Path(output) / name / "chart.bundle") as archive:
                    self.assertEqual(read_rules(self.chart_dir, channel="stable"),
                                     json.loads(archive.read("catalog.json"))["definitions"])

    def test_preview_requires_package_evidence_client(self) -> None:
        with tempfile.TemporaryDirectory() as output:
            for version in (0, 2731, 2980):
                with self.subTest(version=version), self.assertRaisesRegex(ValueError, "2981"):
                    build_bundle(self.chart_dir, Path(output), 18, minimum_app_version_code=version)

    def test_nested_package_evidence_requires_compatible_client(self) -> None:
        leaf = {"evidence": "requested_permission"}
        condition = {"all": [{"evidence": "archive_entry"}, {"not": {"any": [leaf]}}]}
        self.assertEqual(2981, calculation_version_floor({"kind": "predicate", "predicate": {"condition": condition}}))
        self.assertEqual(2981, calculation_version_floor({"kind": "facets", "facets": {"items": [{"condition": condition}]}}))

    def test_invalid_package_evidence(self) -> None:
        rules = {rule["id"]: rule for rule in read_rules(self.chart_dir)}
        for slug, invalid in [("adaptive-icon", "unknown"), ("live-update-notification", "bad/name")]:
            for operator, names in [("equal", ["adaptive"]), ("contains_any", [invalid]), ("contains_any", [])]:
                rule = deepcopy(rules["official." + slug])
                rule["calculation"]["predicate"].update(operator=operator, value={"strings": names})
                with self.subTest(slug=slug, names=names), self.assertRaises(ValueError):
                    validate_calculation(rule, rule["id"])

    def test_schema_declares_manifest_attribute_evidence(self) -> None:
        schema = json.loads(
            (self.chart_dir / "schema/v1/chart-rule.schema.json").read_text(
                encoding="utf-8"
            )
        )
        condition = schema["$defs"]["condition"]
        attribute = schema["$defs"]["manifestAttribute"]

        self.assertIn("manifest_attribute", condition["properties"]["evidence"]["enum"])
        self.assertEqual(
            ["element", "name", "boolean"],
            attribute["required"],
        )
        self.assertEqual("application", attribute["properties"]["element"]["const"])

    def test_schema_declares_optional_facet_short_titles(self) -> None:
        schema = json.loads(
            (self.chart_dir / "schema/v1/chart-rule.schema.json").read_text(
                encoding="utf-8"
            )
        )
        facet = schema["$defs"]["facetsCalculation"]["properties"]["facets"][
            "properties"
        ]["items"]["items"]

        self.assertNotIn("shortTitle", facet["required"])
        self.assertEqual(
            {"$ref": "#/$defs/facetText"},
            facet["properties"]["shortTitle"],
        )

    def test_stable_bundle_excludes_preview_only_rules(self) -> None:
        with tempfile.TemporaryDirectory() as output:
            manifest = build_bundle(
                self.chart_dir,
                Path(output),
                10,
                channel="stable",
                minimum_app_version_code=123,
            )
            with zipfile.ZipFile(Path(output) / "chart.bundle") as archive:
                catalog = json.loads(archive.read("catalog.json"))

        self.assertEqual(
            ["official.flutter", "official.itgsa", "official.mta", "official.reactivex"],
            [rule["id"] for rule in catalog["definitions"]],
        )
        self.assertEqual(123, manifest["minimumAppVersionCode"])

    def test_native_library_rule_rejects_incompatible_operator(self) -> None:
        flutter_rule = next(
            rule for rule in read_rules(self.chart_dir) if rule["id"] == "official.flutter"
        )
        invalid_rule = deepcopy(flutter_rule)
        invalid_rule["calculation"]["predicate"]["operator"] = "equal"

        with self.assertRaisesRegex(ValueError, "must use contains"):
            validate_calculation(invalid_rule, invalid_rule["id"])

    def test_live_update_icon_follows_theme(self) -> None:
        rule = next(
            rule for rule in read_rules(self.chart_dir) if rule["id"] == "official.live-update-notification"
        )
        self.assertEqual("monochrome", rule["icon"]["renderMode"])
        self.assertEqual("on_surface", rule["icon"].get("tintRole"))

    def test_flutter_rule_preserves_brand_colors(self) -> None:
        flutter_rule = next(
            rule for rule in read_rules(self.chart_dir) if rule["id"] == "official.flutter"
        )

        self.assertEqual("original", flutter_rule["icon"]["renderMode"])
        self.assertEqual("https://flutter.dev/", flutter_rule["details"]["referenceUrl"])

    def test_predictive_back_rule_uses_theme_aware_icon_and_explicit_manifest_opt_in(
        self,
    ) -> None:
        rule = next(
            rule
            for rule in read_rules(self.chart_dir)
            if rule["id"] == "official.predictive-back-gesture"
        )
        predicate = rule["calculation"]["predicate"]

        self.assertEqual(3, rule["revision"])
        self.assertEqual("monochrome", rule["icon"]["renderMode"])
        self.assertEqual("on_surface", rule["icon"]["tintRole"])
        icon = (self.chart_dir / rule["icon"]["asset"]).read_text(encoding="utf-8")
        self.assertIn('viewBox="0 0 1024 1024"', icon)
        self.assertIn('M171 392.75L378.75 582', icon)
        self.assertNotIn("clip-path", icon)
        self.assertEqual("artifact", rule["fingerprint"])
        self.assertEqual("manifest_attribute", predicate["evidence"])
        self.assertEqual("equal", predicate["operator"])
        self.assertEqual(
            {
                "manifestAttribute": {
                    "element": "application",
                    "name": "android:enableOnBackInvokedCallback",
                    "boolean": True,
                }
            },
            predicate["value"],
        )
        self.assertEqual(
            "https://developer.android.com/guide/navigation/custom-back/predictive-back-gesture",
            rule["details"]["referenceUrl"],
        )

    def test_manifest_attribute_rejects_unsafe_attribute_names(self) -> None:
        rule = next(
            rule
            for rule in read_rules(self.chart_dir)
            if rule["id"] == "official.predictive-back-gesture"
        )
        invalid_rule = deepcopy(rule)
        invalid_rule["calculation"]["predicate"]["value"]["manifestAttribute"][
            "name"
        ] = "tools:replace"

        with self.assertRaisesRegex(ValueError, "safe boolean attribute"):
            validate_calculation(invalid_rule, invalid_rule["id"])

    def test_every_rule_has_localized_details_and_an_https_reference(self) -> None:
        for rule in read_rules(self.chart_dir):
            details = rule["details"]
            self.assertTrue(details["description"]["translations"]["en"])
            self.assertTrue(details["description"]["translations"]["zh-Hans"])
            self.assertTrue(details["referenceUrl"].startswith("https://"))

    def test_rule_details_reject_unsafe_reference_urls(self) -> None:
        details = {
            "description": {
                "translations": {"en": "Description", "zh-Hans": "介绍"}
            },
            "referenceUrl": "javascript:alert(1)",
        }

        with self.assertRaisesRegex(ValueError, "invalid reference URL"):
            validate_details(details, "official.unsafe")

    def test_itgsa_rule_keeps_all_detection_data_in_ordered_facets(self) -> None:
        itgsa_rule = next(
            rule for rule in read_rules(self.chart_dir) if rule["id"] == "official.itgsa"
        )
        facets = itgsa_rule["calculation"]["facets"]["items"]
        self.assertEqual(6, itgsa_rule["revision"])
        self.assertEqual(
            "https://www.itgsa.com/", itgsa_rule["details"]["referenceUrl"]
        )
        self.assertEqual(
            ["voip-service-kit", "fair-runtime-memory", "security-paste-view", "sharedview-kit"],
            [facet["id"] for facet in facets],
        )
        self.assertEqual(
            {"en": "VoIP", "zh-Hans": "VoIP"},
            facets[0]["shortTitle"]["translations"],
        )
        self.assertEqual(
            {"en": "Fair Memory", "zh-Hans": "公平运存机制"},
            facets[1]["shortTitle"]["translations"],
        )
        self.assertNotIn("shortTitle", facets[2])
        self.assertEqual(
            {"en": "SharedView", "zh-Hans": "无缝动画"},
            facets[3]["shortTitle"]["translations"],
        )
        voip_queries = facets[0]["condition"]["value"]["dexClasses"]
        self.assertEqual("Lcom/voip/service/", voip_queries[0]["name"]["value"])
        self.assertEqual(
            ["com.voip.service.ICallKitService"],
            voip_queries[1]["stringConstants"],
        )
        self.assertEqual(
            [
                {
                    "definingClass": "Landroid/os/Parcel;",
                    "name": "writeInterfaceToken",
                    "parameterTypes": ["Ljava/lang/String;"],
                }
            ],
            voip_queries[1]["methodReferences"],
        )

        fair_conditions = facets[1]["condition"]["any"]
        self.assertEqual(
            {"dex_class", "manifest_receiver_action"},
            {condition["evidence"] for condition in fair_conditions},
        )
        fair_dex_condition = next(
            condition
            for condition in fair_conditions
            if condition["evidence"] == "dex_class"
        )
        fair_queries = fair_dex_condition["value"]["dexClasses"]
        self.assertEqual(
            {"itgsa.intent.action.TRIM", "itgsa.intent.action.KILL"},
            set(fair_queries[0]["stringConstants"]),
        )
        self.assertEqual(
            {"<init>", "addAction"},
            {
                reference["name"]
                for reference in fair_queries[0]["methodReferences"]
            },
        )

        security_queries = facets[2]["condition"]["value"]["dexClasses"]
        self.assertEqual(
            "Lcom/os/widget/SecurityPasteView;",
            security_queries[0]["name"]["value"],
        )
        self.assertEqual(
            ["os.intent.action.request_security_clip"],
            security_queries[1]["stringConstants"],
        )
        self.assertEqual(
            {"<init>", "setAction"},
            {
                reference["name"]
                for reference in security_queries[1]["methodReferences"]
            },
        )
        sharedview_queries = facets[3]["condition"]["value"]["dexClasses"]
        self.assertEqual(
            "starts_with",
            sharedview_queries[0]["name"]["operator"],
        )
        self.assertEqual(
            "Lcom/itgsa/animation/sharedview/",
            sharedview_queries[0]["name"]["value"],
        )

    def test_mta_rule_keeps_all_detection_data_in_ordered_facets(self) -> None:
        mta_rule = next(
            rule for rule in read_rules(self.chart_dir) if rule["id"] == "official.mta"
        )
        facets = mta_rule["calculation"]["facets"]["items"]
        self.assertEqual(2, mta_rule["revision"])
        self.assertEqual("original", mta_rule["icon"]["renderMode"])
        self.assertEqual(
            "https://www.mta-trans.com/", mta_rule["details"]["referenceUrl"]
        )
        self.assertEqual(
            ["onetap-kit"],
            [facet["id"] for facet in facets],
        )
        self.assertEqual(
            {"en": "OneTap", "zh-Hans": "一碰传"},
            facets[0]["shortTitle"]["translations"],
        )
        onetap_queries = facets[0]["condition"]["value"]["dexClasses"]
        self.assertEqual(
            "starts_with",
            onetap_queries[0]["name"]["operator"],
        )
        self.assertEqual(
            "Lcom/mta/android/onetapsharesdk/",
            onetap_queries[0]["name"]["value"],
        )
        self.assertEqual(
            ["com.mta-trans.onetap.action.BIND_SERVICE"],
            onetap_queries[1]["stringConstants"],
        )
        self.assertEqual(
            {"<init>", "setAction"},
            {
                reference["name"]
                for reference in onetap_queries[1]["methodReferences"]
            },
        )

    def test_reactivex_rule_keeps_generic_archive_and_dex_detection_paths(self) -> None:
        rule = next(
            rule for rule in read_rules(self.chart_dir)
            if rule["id"] == "official.reactivex"
        )
        facets = rule["calculation"]["facets"]["items"]

        self.assertEqual("monochrome", rule["icon"]["renderMode"])
        self.assertEqual(
            ["rxjava", "rxkotlin", "rxandroid"],
            [facet["id"] for facet in facets],
        )
        rxjava_conditions = facets[0]["condition"]["any"]
        self.assertEqual(
            {"archive_entry", "dex_class"},
            {condition["evidence"] for condition in rxjava_conditions},
        )
        self.assertEqual(
            ["META-INF/rxjava.properties"],
            rxjava_conditions[0]["value"]["strings"],
        )
        self.assertEqual(
            "Lio/reactivex/",
            rxjava_conditions[1]["value"]["dexClasses"][1]["name"]["value"],
        )

    def test_archive_entry_rejects_traversal(self) -> None:
        rule = next(
            rule for rule in read_rules(self.chart_dir)
            if rule["id"] == "official.reactivex"
        )
        invalid_rule = deepcopy(rule)
        invalid_rule["calculation"]["facets"]["items"][0]["condition"]["any"][0][
            "value"
        ]["strings"] = ["../rxjava.properties"]

        with self.assertRaisesRegex(ValueError, "safe entry names"):
            validate_calculation(invalid_rule, invalid_rule["id"])

    def test_unknown_evidence_is_rejected(self) -> None:
        itgsa_rule = next(
            rule for rule in read_rules(self.chart_dir) if rule["id"] == "official.itgsa"
        )
        invalid_rule = deepcopy(itgsa_rule)
        invalid_rule["calculation"]["facets"]["items"][0]["condition"][
            "evidence"
        ] = "app_capability"

        with self.assertRaisesRegex(ValueError, "Unsupported rule evidence"):
            validate_calculation(invalid_rule, invalid_rule["id"])

    def test_duplicate_facet_ids_are_rejected(self) -> None:
        itgsa_rule = next(
            rule for rule in read_rules(self.chart_dir) if rule["id"] == "official.itgsa"
        )
        invalid_rule = deepcopy(itgsa_rule)
        invalid_rule["calculation"]["facets"]["items"][1]["id"] = (
            "voip-service-kit"
        )

        with self.assertRaisesRegex(ValueError, "Facet id is duplicated"):
            validate_calculation(invalid_rule, invalid_rule["id"])

    def test_facet_short_title_requires_complete_translations(self) -> None:
        itgsa_rule = next(
            rule for rule in read_rules(self.chart_dir) if rule["id"] == "official.itgsa"
        )
        invalid_rule = deepcopy(itgsa_rule)
        del invalid_rule["calculation"]["facets"]["items"][0]["shortTitle"][
            "translations"
        ]["zh-Hans"]

        with self.assertRaisesRegex(ValueError, "invalid translated facet.*shortTitle"):
            validate_calculation(invalid_rule, invalid_rule["id"])


if __name__ == "__main__":
    unittest.main()
