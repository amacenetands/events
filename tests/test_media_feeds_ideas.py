from src.media import feeds as F

WP = """<?xml version="1.0"?><rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
<channel><title>t</title><item><title>Tickets Alert: Festive Family Tour</title>
<link>https://www.ianvisits.co.uk/articles/tickets-alert-x-1/</link><pubDate>Thu, 17 Dec 2026 10:00:03 +0000</pubDate>
<category><![CDATA[London Ticket Alert]]></category><description><![CDATA[<p>Tours for kids</p>]]></description></item></channel></rss>"""


def test_idea_outlets_registered():
    for k in ("redhead", "ianvisitstickets"):
        assert k in F.FEEDS and k in F.FEED_META
    assert "cat=14" in F.FEEDS["ianvisitstickets"]


def test_ticket_alert_feed_parses():
    its = F.parse_feed(WP, "ianvisitstickets")
    assert len(its) == 1 and its[0].categories == ["London Ticket Alert"]
    assert its[0].published.year == 2026
