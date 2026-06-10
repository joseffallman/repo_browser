from .stac import fetch_stac_items, get_stac_access_token


# @celery.task(bind=True, name="hojd.routes.download_and_create_hojd")
def download_and_create_hojd(self, bbox):
    """Celery task to hämta markhöjdmodell via STAC och skapa manifest + access token.

    Rate limiting:
    - Max 240 requests/min till Lantmäteriet (4 req/sec, 0.25s mellan requests)
    - Max 10 items per bbox search
    - Max 20 asset-filer per nedladdning (begränsar total requests)
    - Bara hämtar data/thumbnail/overview assets
    """
    items = fetch_stac_items(bbox, collections=None, max_items=10)
    # collections = ["dtm-cog"]

    if not items:
        raise RuntimeError("Ingen markhöjddata hittades för den angivna bboxen")

    token, expires_at = get_stac_access_token()

    return {
        "geojson": items,
        "access_token": token,
        "expires_at": expires_at,
    }
