"""Press PriceCreator's «Старт імпорту» for one XML source (same request the button sends).

    PRICECREATOR_UUID=... python tools/start_import.py <feed_url> <shop_id> <source_id>

Options stay off, exactly as in the manual import: «вимкнути відсутні»,
«ігнорування ієрархії», «оновити зображення». Existing cards bound to the
source are updated, only offers that are new to the source are created.
Exits non-zero if PriceCreator does not accept the request, so the run shows red.
"""
import json
import os
import sys
from urllib.parse import urlencode
from urllib.request import Request, urlopen

START = "https://pricecreator.rozetka.market/xml/start?"

def accepted_job(data, source):
    # A queued job has process=1 even when response is still -1.
    # Rejections can echo the XML source id in place of a job id.
    if not isinstance(data, dict):
        return None
    job = str(data.get("id"))
    if not (job.isascii() and job.isdigit() and 0 < len(job) <= 19):
        return None
    if int(job) == 0 or int(job) == int(source) or str(data.get("process")) != "1":
        return None
    return job


def main(feed, shop, source):
    if (feed, shop, source) != ("https://mtprodavec-alt.github.io/planeta-feeds-47931/feed.xml",
                               "47931", "34503"):
        sys.exit("Unexpected PriceCreator target")
    uuid = os.environ.get("PRICECREATOR_UUID")
    if not uuid:
        sys.exit("PRICECREATOR_UUID is not set")
    query = urlencode({
        "link": feed, "shopid": shop, "uuid": uuid, "sourceid": source,
        "dectivateold": "false", "clearimages": "false", "clearparent": "false",
        "cron_responce_code": "Відповідь сервера",
    })
    # A transport error can follow a successful start. Do not start it twice.
    try:
        req = Request(START + query, headers={"User-Agent": "feed-sync/1.0", "Accept": "application/json"})
        with urlopen(req, timeout=300) as r:
            data = json.loads(r.read())
    except (OSError, ValueError) as exc:
        sys.exit(f"Import result unknown ({type(exc).__name__}). Check PriceCreator before retrying.")
    job = accepted_job(data, source)
    if not job:
        sys.exit("New-item import not confirmed. Check the source and shop settings in PriceCreator.")
    print("New-item import queued, PriceCreator job id", job)


if __name__ == "__main__":
    main(*sys.argv[1:4])
