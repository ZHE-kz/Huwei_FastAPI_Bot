import unittest

from footprints import merge_footprint_locations


class FootprintTests(unittest.TestCase):
    def test_enriches_new_and_legacy_image_recognition_history(self):
        locations = [
            {"title": "雲林布袋戲館", "latitude": 23.709, "longitude": 120.431},
            {"title": "無座標地點", "latitude": None, "longitude": None},
        ]
        history = [
            {
                "id": "new",
                "history_type": "image_recognition",
                "location_name": "虎尾郡役所（雲林布袋戲館）",
                "_recognition_text": "",
            },
            {
                "id": "legacy",
                "history_type": "image_recognition",
                "location_name": "",
                "_recognition_text": "歡迎來到雲林布袋戲館。",
            },
            {"id": "itinerary", "history_type": "", "location_name": ""},
        ]

        result = merge_footprint_locations(history, locations)

        self.assertEqual(result[0]["location_name"], "雲林布袋戲館")
        self.assertEqual(result[0]["latitude"], 23.709)
        self.assertEqual(result[1]["longitude"], 120.431)
        self.assertNotIn("latitude", result[2])
        self.assertTrue(all("_recognition_text" not in item for item in result))

    def test_rejects_coordinates_outside_taiwan(self):
        history = [{"history_type": "image_recognition", "location_name": "假地點"}]
        locations = [{"title": "假地點", "latitude": 0, "longitude": 0}]
        self.assertNotIn("latitude", merge_footprint_locations(history, locations)[0])


if __name__ == "__main__":
    unittest.main()
