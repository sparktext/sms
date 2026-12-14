from django.contrib.staticfiles import finders
from django.test import TestCase


class TeamPageTests(TestCase):
    def test_both_founders_with_their_photos(self):
        html = self.client.get("/team/").content.decode()
        for name, role, photo in (("Rizwan Shaikh", "Co-founder, SparkText", "rizwan-shaikh"),
                                  ("Ranjit Nirmale", "Co-founder and Chief Product Officer, SparkText", "ranjit-nirmale")):
            self.assertIn(f">{name}</h2>", html)
            self.assertIn(f">{role}</p>", html)
            self.assertIn(f"img/team/{photo}", html)
            self.assertIsNotNone(finders.find(f"img/team/{photo}.jpg"))
        self.assertLess(html.index("Ranjit Nirmale</h2>"), html.index("Rizwan Shaikh</h2>"))

    def test_linked_from_every_page(self):
        self.assertEqual(self.client.get("/about/").content.decode().count('href="/team/"'), 3)   # menu, phone, footer
