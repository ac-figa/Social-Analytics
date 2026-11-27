"""
Thin, resilient client for the Meta Facebook Graph API (Page videos/reels).

Same design as instagramanalyticspipeline/src/graph_client.py -- both hit
the same underlying Graph API, so the batching/retry/error-handling shape
is deliberately identical:
- Video listing paginates via the standard `paging.next` cursor.
- Video details + insights are fetched via the Graph API *batch* endpoint
  (up to 50 sub-requests per HTTP call).
- A batch sub-request failing never aborts the run: failures are isolated,
  logged with the Video_ID, and retried individually.
- A token/permission failure (OAuthException, code 190) aborts the whole
  run immediately.

`/{video-id}/video_insights` (total_video_views and friends) was tried
first but confirmed live, across both regular videos and Reels, to
return a successful 200 with every metric hardcoded to 0 for this
account/Page -- not an error, not permission-related (read_insights
present and working), just silently wrong data.

The metrics that matter (views, organic views, watch time) *do* work,
just via a different ID: every video has a distinct Page Post ID
(`detail["post_id"]`), and `/{page-id}_{post-id}/insights` -- the older,
separate Page Post Insights API -- returns real numbers for
`post_video_views`, `post_video_views_organic`,
`post_video_avg_time_watched`, and `post_video_view_time`. Confirmed
against a real video with 32 likes: video-level insights reported 0
everywhere, post-level insights reported 1872 views. `post_impressions`
and every impressions-metric variant tried return "not a valid insights
metric" -- Meta appears to have deprecated Page post impressions
entirely, same as it deprecated Instagram's `impressions` metric (see
instagramanalyticspipeline/docs/API_NOTES.md) -- so `Impressions` stays
`None`, genuinely unavailable rather than unfetched. `Shares` was also
re-checked directly on the post object and simply isn't returned at all.

Some entries in `/{page-id}/videos` are not real published Page posts at
all -- confirmed live (Aug 2026) via the dashboard's Browse tab, where a
chunk of videos showed up with no caption at all. Checked directly: these
have no `description`, no `likes` object (not even `{total_count: 0}` --
the key is absent entirely, unlike `comments` which is always present),
and don't appear in the Page's own `/posts` feed under their `post_id` at
all. Not Reels either (checked `/video_reels` directly -- it only
returned the properly-published ones). Best guess: leftover/duplicate
upload artifacts, not content ever actually published to the Page.
`pipeline.py` filters these out using the missing `likes` object as the
signal (the one field a real post always has, even at zero) rather than
missing `description` (a real post could legitimately have no caption).

See docs/SETUP.md for the full writeup.
"""
import json
import logging
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests

from . import config

log = logging.getLogger(__name__)

VIDEO_LIST_FIELDS = "id,created_time"

VIDEO_DETAIL_FIELDS = (
    "id,description,created_time,permalink_url,length,views,post_id,"
    "likes.summary(true).limit(0),comments.summary(true).limit(0)"
)

# Page Post Insights metrics -- fetched via /{page-id}_{post-id}/insights,
# NOT /video_insights (broken for this account, see module docstring).
POST_INSIGHTS_METRICS = [
    "post_video_views",
    "post_video_views_organic",
    "post_video_avg_time_watched",
    "post_video_view_time",
]

# Same rate-limit codes as the Instagram client -- shared Graph API.
RATE_LIMIT_ERROR_CODES = {4, 17, 32, 613}

BATCH_CHUNK_SIZE = 50
MAX_RETRIES = 5
INITIAL_BACKOFF_SECONDS = 2
MAX_BACKOFF_SECONDS = 20


class GraphAPIError(Exception):
    def __init__(self, message, code=None, error_subcode=None, post_id=None):
        super().__init__(message)
        self.code = code
        self.error_subcode = error_subcode
        self.post_id = post_id

    @property
    def is_object_missing(self) -> bool:
        """True for Meta's "Object with ID '...' does not exist" shape
        (code 100, subcode 33) -- a structural fact about the ID, not a
        per-metric data gap, so retrying other metrics for the same ID
        can never succeed either."""
        return self.code == 100 and self.error_subcode == 33


class TokenExpiredError(GraphAPIError):
    """Fatal: the access token is invalid/expired or lacks permissions."""


class RateLimitedError(GraphAPIError):
    """Fatal for this run: Meta's named app/user/page-level rate-limit
    codes (4/17/32/613) mean a throttle window that resets on the order
    of an hour, not seconds -- confirmed live (Aug 2026) that retrying
    with the usual short exponential backoff (tops out at 16s) just burns
    ~2 minutes per rate-limited post finding nothing, for every one of
    hundreds of posts, without ever actually clearing. Raised immediately,
    no retry, so the run aborts fast with a clear message instead."""


class FacebookGraphClient:
    def __init__(self, access_token=None, page_id=None, base_url=None):
        self.access_token = access_token or config.META_ACCESS_TOKEN
        self.page_id = page_id or config.FB_PAGE_ID
        self.base_url = base_url or config.GRAPH_BASE_URL
        self.session = requests.Session()

    # ---------------------------------------------------------------- #
    # Low-level HTTP helpers
    # ---------------------------------------------------------------- #
    def _get(self, relative_url: str, params: dict) -> dict:
        params = {**params, "access_token": self.access_token}
        url = f"{self.base_url}/{relative_url}"
        for attempt in range(1, MAX_RETRIES + 1):
            resp = self.session.get(url, params=params, timeout=30)
            payload = _safe_json(resp)
            error = payload.get("error") if isinstance(payload, dict) else None
            if error is None and resp.ok:
                return payload
            _raise_or_backoff(error, resp.status_code, attempt, post_id=None)
        raise GraphAPIError(f"Exhausted retries for GET {relative_url}")

    def _batch(self, batch_items: list) -> list:
        data = {
            "access_token": self.access_token,
            "batch": json.dumps(batch_items),
            "include_headers": "false",
        }
        for attempt in range(1, MAX_RETRIES + 1):
            resp = self.session.post(f"{self.base_url}/", data=data, timeout=60)
            if resp.ok:
                result = _safe_json(resp)
                if isinstance(result, list):
                    return result
                error = result.get("error") if isinstance(result, dict) else None
                _raise_or_backoff(error, resp.status_code, attempt, post_id=None)
            else:
                payload = _safe_json(resp)
                error = payload.get("error") if isinstance(payload, dict) else None
                _raise_or_backoff(error, resp.status_code, attempt, post_id=None)
        raise GraphAPIError("Exhausted retries for batch request")

    def get_page_info(self) -> dict:
        """Also exchanges self.access_token for a Page Access Token,
        required for every call below under Meta's "new Pages experience"
        -- the System User token alone authenticates fine but silently
        returns empty results (not an error) for /videos on some accounts,
        which is why this exchange isn't optional. Piggybacked onto this
        call's existing fields param rather than a separate request."""
        payload = self._get(self.page_id, {"fields": "id,name,username,access_token,followers_count"})
        page_token = payload.get("access_token")
        if page_token:
            self.access_token = page_token
        return payload

    # ---------------------------------------------------------------- #
    # Fan demographics (best-effort, experimental -- see docstring)
    # ---------------------------------------------------------------- #
    def get_page_fan_demographics(self) -> dict:
        """Attempts the same follower_demographics insights metric that
        works for Instagram (see instagramanalyticspipeline/src/graph_
        client.py's get_follower_demographics() -- identical request
        shape, just against the Page node instead of the IG User node),
        on the theory that Meta shares this underlying infrastructure
        across both surfaces. Genuinely untested against a real Page as
        of writing: Meta deprecated several of the older page_fans_*
        Page Insights demographic metrics in past API versions, and
        whether this newer metric name is actually available for Pages
        (versus Instagram-only) isn't confirmed. Must call get_page_info()
        first (Page Access Token). Best-effort per breakdown, same as the
        Instagram twin -- a rejected/unsupported metric just logs a
        warning and returns an empty list for that breakdown rather than
        failing the sync; call this pipeline's log output the actual
        answer to whether Meta supports it for Pages."""
        breakdowns = {"age_gender": "age,gender", "country": "country", "city": "city"}
        result = {}
        for key, breakdown in breakdowns.items():
            try:
                payload = self._get(
                    f"{self.page_id}/insights",
                    {
                        "metric": "follower_demographics",
                        "period": "lifetime",
                        "metric_type": "total_value",
                        "breakdown": breakdown,
                    },
                )
                result[key] = _extract_demographics_results(payload)
            except (TokenExpiredError, RateLimitedError):
                raise
            except GraphAPIError as e:
                log.warning("Page fan demographics ('%s') unavailable: %s", breakdown, e)
                result[key] = []
        return result

    # ---------------------------------------------------------------- #
    # Video listing
    # ---------------------------------------------------------------- #
    def get_all_video_ids(self) -> tuple:
        """Returns (items, complete). items is every {"id", "created_time"}
        dict collected before pagination either finished or gave up on
        Meta's /videos edge (includes Reels -- on current Graph API
        versions they appear in this same listing alongside regular
        videos). complete is False when Meta's edge never let pagination
        finish.

        Once a Page accumulates enough videos, that edge starts
        intermittently rejecting requests with a literal "reduce the
        amount of data you're asking for" 500 -- confirmed live
        (Sep 2026), and NOT a hard, deterministic threshold: reordering
        this call ahead of Instagram in the same token (ruling out a
        shared usage budget), shrinking the page size to a floor of 5,
        a taller-than-normal retry budget, and pacing between pages all
        measurably helped some pages succeed but still didn't guarantee
        every page does -- this Page's video count is just large enough
        that Meta's own edge is somewhat unreliable right now, something
        client-side tuning alone can reduce but not eliminate.

        So rather than one bad page after dozens of good ones throwing
        away everything, a page that's still failing after the full
        retry budget ends collection early and returns what's been
        gathered so far with complete=False -- callers must NOT treat
        that as the full catalog (see pipeline.py's mark_missing_as_
        deleted guard, skipped whenever complete is False, since
        soft-deleting every video this run didn't get far enough to see
        again would be worse than just not refreshing them this run).
        TokenExpiredError and RateLimitedError still raise immediately --
        those are real, run-wide problems, not something a partial list
        should paper over."""
        limit = 25
        listing_max_retries = 10
        initial_params = {"fields": VIDEO_LIST_FIELDS, "limit": limit, "access_token": self.access_token}
        next_url = f"{self.base_url}/{self.page_id}/videos?{urlencode(initial_params)}"
        items = []
        while next_url:
            try:
                for attempt in range(1, listing_max_retries + 1):
                    resp = self.session.get(next_url, timeout=30)
                    payload = _safe_json(resp)
                    error = payload.get("error") if isinstance(payload, dict) else None
                    if error is None and resp.ok:
                        break
                    message = (error or {}).get("message") or ""
                    if "reduce the amount of data" in message.lower() and limit > 5:
                        limit = max(5, limit // 2)
                        next_url = _set_query_param(next_url, "limit", limit)
                        log.warning(
                            "Meta asked for a smaller page listing %s/videos -- shrinking to limit=%d and retrying",
                            self.page_id,
                            limit,
                        )
                    _raise_or_backoff(error, resp.status_code, attempt, post_id=None, max_retries=listing_max_retries)
                else:
                    raise GraphAPIError("Exhausted retries listing videos")
            except (TokenExpiredError, RateLimitedError):
                raise
            except GraphAPIError as e:
                log.error(
                    "Giving up on further pages listing %s/videos after %d item(s) already "
                    "collected (pagination incomplete): %s",
                    self.page_id,
                    len(items),
                    e,
                )
                return items, False

            items.extend(payload.get("data", []))

            # A small pause between pages, not just after an error -- this
            # edge is failing on a large fraction of pages even at the
            # smallest size and full retry budget (confirmed live, Sep
            # 2026: dozens of pages, most needing at least one retry,
            # several needing all 10), which looks like Meta's backend
            # under load for this Page's size rather than something purely
            # about this client's request rate -- but firing pages
            # back-to-back can only make that worse, never better.
            time.sleep(0.5)

            raw_next = payload.get("paging", {}).get("next")
            next_url = _set_query_param(raw_next, "limit", limit) if raw_next else None

        log.info("Listed %d videos for Page %s", len(items), self.page_id)
        return items, True

    # ---------------------------------------------------------------- #
    # Video details (batched)
    # ---------------------------------------------------------------- #
    def get_video_details(self, video_ids: list) -> dict:
        results = {}
        for chunk in _chunks(video_ids, BATCH_CHUNK_SIZE):
            batch_items = [
                {"method": "GET", "relative_url": f"{vid}?fields={VIDEO_DETAIL_FIELDS}"}
                for vid in chunk
            ]
            responses = self._batch(batch_items)
            for vid, item in zip(chunk, responses):
                body = _safe_json_str(item.get("body"))
                if item.get("code") == 200 and "error" not in body:
                    results[vid] = body
                else:
                    error = body.get("error", {})
                    log.warning(
                        "Failed to fetch video details for %s: %s",
                        vid,
                        error.get("message", body),
                    )
        return results

    # ---------------------------------------------------------------- #
    # Post insights (batched, with per-post fallback) -- see module
    # docstring for why this is keyed by post_id, not video_id
    # ---------------------------------------------------------------- #
    def get_post_insights(self, video_details: dict) -> dict:
        """video_details: {video_id: detail_dict} from get_video_details(),
        each with a 'post_id' (absent details, e.g. failed ones, are simply
        skipped -- no insights to fetch for those anyway). Returns
        {video_id: {metric_name: value}}."""
        id_pairs = [
            (video_id, detail["post_id"])
            for video_id, detail in video_details.items()
            if detail.get("post_id")
        ]
        results = {}
        failed_post_ids = []

        for chunk in _chunks(id_pairs, BATCH_CHUNK_SIZE):
            batch_items = [
                {
                    "method": "GET",
                    "relative_url": f"{self.page_id}_{post_id}/insights?metric={','.join(POST_INSIGHTS_METRICS)}",
                }
                for _, post_id in chunk
            ]
            responses = self._batch(batch_items)
            for (video_id, post_id), resp in zip(chunk, responses):
                body = _safe_json_str(resp.get("body"))
                if resp.get("code") == 200 and "error" not in body:
                    results[video_id] = _lifetime_values(body.get("data", []))
                else:
                    failed_post_ids.append((video_id, post_id))

        # Falling back to per-metric calls for every failed post is normally
        # fine (an occasional post genuinely lacking one metric), but
        # confirmed live (Nov 2026): Meta started rejecting the entire
        # {page_id}_{post_id} composite object -- "Object with ID '...'
        # does not exist" (code 100, subcode 33) -- for EVERY post,
        # regardless of token type. When that's what's happening, every
        # one of those per-metric calls is guaranteed to fail identically,
        # so grinding through all of them just burns the app's rate limit
        # for nothing -- which was itself what aborted the whole day's
        # sync. After a handful of consecutive posts fail that exact
        # structural way (not a per-post data gap), stop attempting the
        # fallback for the rest of this run.
        pathway_broken = False
        consecutive_structural_failures = 0
        for i, (video_id, post_id) in enumerate(failed_post_ids):
            if pathway_broken:
                results[video_id] = {}
                continue
            salvaged, structural_failure = self._fallback_post_insights_per_metric(post_id)
            results[video_id] = salvaged
            if structural_failure:
                consecutive_structural_failures += 1
                if consecutive_structural_failures >= 3:
                    log.error(
                        "Page Post Insights looks broken for this run (3 consecutive posts "
                        "failed with Meta's \"object does not exist\" error, not a per-post "
                        "data gap) -- skipping insights for the remaining %d post(s) rather "
                        "than burning the rate limit on calls that can't succeed.",
                        len(failed_post_ids) - i - 1,
                    )
                    pathway_broken = True
            else:
                consecutive_structural_failures = 0

        return results

    def _fallback_post_insights_per_metric(self, post_id: str) -> tuple:
        """Returns (salvaged, structural_failure). structural_failure is
        True when even the first metric fails with GraphAPIError.is_object_
        missing -- at that point every other metric is guaranteed to fail
        the exact same way (it's the object ID that's rejected, not the
        metric), so there's no reason to spend 3 more calls finding that
        out per post."""
        composite_id = f"{self.page_id}_{post_id}"
        salvaged = {}
        for metric in POST_INSIGHTS_METRICS:
            try:
                payload = self._get(f"{composite_id}/insights", {"metric": metric})
                salvaged.update(_lifetime_values(payload.get("data", [])))
            except (TokenExpiredError, RateLimitedError):
                raise
            except GraphAPIError as e:
                log.warning(
                    "Post insight '%s' unavailable for post %s: %s", metric, composite_id, e
                )
                salvaged[metric] = None
                if e.is_object_missing:
                    for remaining in POST_INSIGHTS_METRICS:
                        salvaged.setdefault(remaining, None)
                    return salvaged, True
        return salvaged, False


# ---------------------------------------------------------------------- #
# Module-level helpers (identical logic to the Instagram client -- same API)
# ---------------------------------------------------------------------- #
def _lifetime_values(metric_objs: list) -> dict:
    """Post Insights metrics come back with both a 'lifetime' and a 'day'
    period in the same response -- we only want the lifetime total."""
    return {
        m["name"]: _extract_metric_value(m) for m in metric_objs if m.get("period") == "lifetime"
    }


def _extract_demographics_results(payload: dict) -> list:
    """Pulls the [{"dimension_values": [...], "value": N}, ...] rows out
    of a follower_demographics (metric_type=total_value, breakdown=...)
    response. Written defensively -- returns [] rather than raising on
    any shape this doesn't expect, since whether Pages even support this
    metric at all is unconfirmed; a parsing miss should degrade to "no
    demographics this run", never break the sync."""
    try:
        data = payload.get("data", [])
        if not data:
            return []
        breakdowns = data[0].get("total_value", {}).get("breakdowns", [])
        if not breakdowns:
            return []
        return breakdowns[0].get("results", [])
    except (AttributeError, IndexError, TypeError) as e:
        log.warning("Unexpected follower_demographics response shape: %s", e)
        return []


def _extract_metric_value(metric_obj: dict):
    if "total_value" in metric_obj:
        return metric_obj["total_value"].get("value")
    values = metric_obj.get("values")
    if values:
        return values[-1].get("value")
    return None


def _chunks(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _safe_json(resp) -> dict:
    try:
        return resp.json()
    except ValueError:
        return {}


def _set_query_param(url: str, key: str, value) -> str:
    """Overrides one query param on a full URL, keeping everything else
    (including Meta's own opaque `after` cursor and access_token) intact
    -- used to shrink `limit` on a paging.next URL we didn't build
    ourselves."""
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query))
    query[key] = str(value)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _safe_json_str(body_str) -> dict:
    if body_str is None:
        return {}
    try:
        return json.loads(body_str)
    except (TypeError, ValueError):
        return {}


def _raise_or_backoff(error, status_code, attempt, post_id, max_retries=MAX_RETRIES):
    if error is None and status_code and status_code < 500 and status_code != 429:
        raise GraphAPIError(f"HTTP {status_code} with no error body", post_id=post_id)

    code = error.get("code") if error else None
    error_subcode = error.get("error_subcode") if error else None
    message = error.get("message") if error else f"HTTP {status_code}"

    if code == 190:
        raise TokenExpiredError(
            f"Access token invalid/expired or missing permissions: {message}. "
            f"See docs/SETUP.md to regenerate.",
            code=code,
            post_id=post_id,
        )

    if code in RATE_LIMIT_ERROR_CODES:
        raise RateLimitedError(
            f"Meta rate limit hit (code={code}): {message}. This is an app/user/page-level "
            f"throttle that resets in roughly an hour, not something a short retry clears -- "
            f"wait and re-run rather than retrying immediately.",
            code=code,
            post_id=post_id,
        )

    retryable = status_code == 429 or (status_code and status_code >= 500)
    if not retryable or attempt >= max_retries:
        raise GraphAPIError(message, code=code, error_subcode=error_subcode, post_id=post_id)

    backoff = min(MAX_BACKOFF_SECONDS, INITIAL_BACKOFF_SECONDS * (2 ** (attempt - 1)))
    log.warning(
        "Rate limited / transient error (code=%s, http=%s): %s -- retrying in %ds "
        "(attempt %d/%d)",
        code,
        status_code,
        message,
        backoff,
        attempt,
        max_retries,
    )
    time.sleep(backoff)
