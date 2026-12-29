import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from geolocation import GeoLocator


class GeoLocationTests(unittest.TestCase):
    def locator(self, record):
        reader = Mock()
        reader.metadata.return_value = SimpleNamespace(database_type="DBIP-City-Lite", build_epoch=123)
        reader.get.return_value = record
        with patch("geolocation.maxminddb.open_database", return_value=reader):
            locator = GeoLocator(Path("synthetic.mmdb"))
        self.addCleanup(locator.close)
        return locator, reader

    def test_geolocates_stored_ip_and_resolves_timezone_offline_in_longitude_latitude_order(self):
        locator, reader = self.locator({
            "city": {"names": {"en": "Bekasi"}}, "country": {"names": {"en": "Indonesia"}},
            "subdivisions": [{"names": {"en": "West Java"}}],
            "location": {"latitude": -6.2, "longitude": 106.8},
        })
        with patch("geolocation.get_tz", return_value="Asia/Jakarta") as timezone:
            location = locator.lookup("8.8.8.8")
        timezone.assert_called_once_with(106.8, -6.2)
        reader.get.assert_called_once_with("8.8.8.8")
        self.assertEqual(location["city"], "Bekasi")
        self.assertEqual(location["region"], "West Java")
        self.assertEqual(location["timezone"], "Asia/Jakarta")
        self.assertNotIn("vpn", location)

    def test_does_not_lookup_private_reserved_multicast_or_ipv6_addresses(self):
        locator, reader = self.locator({})
        for address in ("127.0.0.1", "10.0.0.1", "192.0.2.1", "224.0.0.1"):
            self.assertEqual(locator.lookup(address)["status"], "non_public")
        for address in ("::1", "2606:4700::1111"):
            self.assertEqual(locator.lookup(address)["status"], "unsupported")
        reader.get.assert_not_called()
        self.assertEqual(GeoLocator(None).lookup("8.8.8.8")["status"], "not_configured")
        locator.allow_ipv6 = True
        self.assertEqual(locator.lookup("::1")["status"], "non_public")
        locator.lookup("2606:4700::1111")
        reader.get.assert_called_once_with("2606:4700::1111")

    def test_missing_records_and_invalid_coordinates_do_not_invent_city_pin_or_timezone(self):
        locator, reader = self.locator(None)
        self.assertEqual(locator.lookup("8.8.8.8"), {"status": "not_found"})
        reader.get.return_value = {
            "country": {"names": {"en": "Indonesia"}},
            "location": {"latitude": float("nan"), "longitude": 181},
        }
        with patch("geolocation.get_tz") as timezone:
            location = locator.lookup("8.8.4.4")
        timezone.assert_not_called()
        self.assertIsNone(location["city"])
        self.assertIsNone(location["latitude"])
        self.assertIsNone(location["longitude"])
        self.assertIsNone(location["timezone"])

    def test_changed_ip_uses_a_new_record_and_does_not_keep_previous_city(self):
        locator, reader = self.locator({})
        reader.get.side_effect = [
            {"city": {"names": {"en": "Bekasi"}}},
            {"city": {"names": {"en": "Colombo"}}},
        ]
        self.assertEqual(locator.lookup("8.8.8.8")["city"], "Bekasi")
        self.assertEqual(locator.lookup("8.8.4.4")["city"], "Colombo")

    def test_invalid_database_configuration_fails_explicitly(self):
        with patch("geolocation.maxminddb.open_database", side_effect=FileNotFoundError("synthetic")):
            with self.assertRaises(FileNotFoundError):
                GeoLocator(Path("missing.mmdb"))
        reader = Mock()
        reader.metadata.return_value = SimpleNamespace(database_type="Country")
        with patch("geolocation.maxminddb.open_database", return_value=reader):
            with self.assertRaisesRegex(ValueError, "DB-IP City Lite"):
                GeoLocator(Path("wrong.mmdb"))
        reader.close.assert_called_once()
