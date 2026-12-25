import json
import re
from urllib.parse import quote, urlparse
from urllib.request import urlopen

PREFIX = "https://www.ardmediathek.de/video/"


def failure_status(status):
    if status.startswith("Failed:") and "[ARDMediathek]" in status:
        restriction = re.search(r"age verified users or after (\d{1,2}:\d{2})\b", status)
        if restriction:
            return f"Failed: Age limit – try after {restriction[1]} (German time)"
    return status


def words(text):
    text = text.casefold().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")
    return re.findall(r"\w+", text)


def film_collection(item):
    collection = (item.get("show") or {}).get("title") or ""
    return bool(re.search(r"\b(?:spiel|fernseh|kino)?filme?\b", collection, re.I))


def video_details(video_id, website):
    url = "https://api.ardmediathek.de/page-gateway/pages/ard/item/" + video_id
    with urlopen(url, timeout=12) as response:
        page = json.load(response)
    player = next((w for w in page.get("widgets", [])
                   if w.get("type") == "player_ondemand"), None)
    if not player:
        raise ValueError("No ARD video found")
    description = f'{player.get("synopsis") or ""} {page.get("descriptionSeo") or ""}'
    film = film_collection(player) or re.search(r"\b(spiel|kino|fernseh)film\b", description, re.I)
    duration = ((page.get("tracking") or {}).get("atiCustomVars") or {}).get("clipLength") or 0
    if duration >= 65 * 60 and words(player["title"]) == words((player.get("show") or {}).get("title") or ""):
        film = True
    return dict(duration=duration, title=player["title"], channel=player["publicationService"]["name"],
                catalog_type="Film" if film else "Other", url_website=website)


def catalog(term, broadcaster):
    if term.startswith(PREFIX):
        path = urlparse(term).path.rstrip("/")
        video_id = path.split("/")[-1]
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", video_id):
            raise ValueError("Invalid ARD video ID")
        return [video_details(video_id, "https://www.ardmediathek.de" + path)]

    query = words(term)
    if not query or "://" in term:
        return []
    url = ("https://api.ardmediathek.de/search-system/search/vods/ard?query="
           + quote(term, safe="") + "&platform=MEDIA_THEK")
    with urlopen(url, timeout=10) as response:
        results = json.load(response)
    rows = {}
    for item in results.get("teasers") or []:
        title = item.get("longTitle") or ""
        channel = (item.get("publicationService") or {}).get("name") or "ARD"
        duration = item.get("duration") or 0
        video_id = item.get("id")
        if (broadcaster not in (None, "ARD", channel) or duration < 65 * 60
                or not video_id or video_id in rows
                or not all(word in " ".join(words(title)) for word in query)):
            continue
        website = PREFIX + video_id
        if not film_collection(item):
            # Standalone films can be grouped under a series name.
            if words(title) != query:
                continue
            try:
                details = video_details(video_id, website)
            except (OSError, ValueError, KeyError):
                continue
            if details["catalog_type"] != "Film":
                continue
        rows[video_id] = dict(title=title, channel=channel, duration=duration,
                              catalog_type="Film", url_website=website)
    return list(rows.values())
