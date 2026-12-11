/* PinSaver service worker.
 *
 * The system share sheet navigates to POST /share, and this worker turns that navigation into
 * an ordinary API request, then answers with a redirect to the outcome page. Everything else -
 * every page, image and stylesheet - goes to the network untouched: there is no caching here at
 * all, so a new release can never be served from a stale cache.
 *
 * The worker exists for two reasons: the share target needs it (a share POST is a navigation
 * the worker intercepts), and Android refuses to install an app whose worker has no fetch
 * handler.
 */
"use strict";

const SAVE_URL = "/api/pins/resolve";
const UPLOAD_URL = "/api/pins/web/upload";
const RESULT_URL = "/share";
const REQUEST_HEADER = "X-PinSaver-Request";

self.addEventListener("fetch", (event) => {
    const url = new URL(event.request.url);
    if (event.request.method !== "POST" || url.pathname !== RESULT_URL) return;
    event.respondWith(handleShare(event.request));
});

/* Read the shared link - or the shared picture - out of the multipart body and ask the server
   to save it. */
async function handleShare(request) {
    /* The three fields travel as they are, never glued together: Pinterest puts the link into
       `text` and the pin's title into `title`, so only the server can tell which part is the
       link - and a title glued to a short link used to break the lookup. A shared picture
       arrives in `files` instead, and is saved byte for byte. */
    const payload = {};
    let files = [];
    try {
        const form = await request.formData();
        for (const name of ["url", "text", "title"]) {
            const value = form.get(name);
            payload[name] = typeof value === "string" ? value.trim() : "";
        }
        files = form.getAll("files").filter(
            (value) => value && typeof value !== "string" && (value.type || "").startsWith("image/")
        );
    } catch (error) {
        return Response.redirect(`${RESULT_URL}?error=empty`, 303);
    }

    if (files.length) return uploadPictures(files);

    if (!payload.url && !payload.text && !payload.title) {
        return Response.redirect(`${RESULT_URL}?error=empty`, 303);
    }

    let response;
    try {
        response = await fetch(SAVE_URL, {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                [REQUEST_HEADER]: "1"
            },
            body: JSON.stringify(payload)
        });
    } catch (error) {
        return serverIsDown();
    }

    const data = await response.json().catch(() => null);

    if (!response.ok || !data || typeof data !== "object") {
        /* An Access login page served with 200, a Traefik error page or an empty body all
           parse to nothing: there is no outcome to show, so say what actually happened. */
        if (!data) return serverIsDown();
        return Response.redirect(
            `${RESULT_URL}?error=${encodeURIComponent(data.detail || "unknown")}`,
            303
        );
    }

    return outcome(data);
}

/* The pictures the share sheet carried: the server stores the bytes themselves, the way the
   site's own "Upload" does. The file name stands in for the page it came from, since a
   picture shared from the gallery has none. */
async function uploadPictures(files) {
    let saved = 0;
    let last = null;

    for (const file of files) {
        let response;
        try {
            response = await fetch(UPLOAD_URL, {
                method: "POST",
                headers: {
                    "Content-Type": file.type || "application/octet-stream",
                    [REQUEST_HEADER]: "1",
                    "X-PinSaver-Page-Url": encodeURIComponent(`share:${file.name || "image"}`)
                },
                body: file
            });
        } catch (error) {
            return serverIsDown();
        }

        const data = await response.json().catch(() => null);
        if (!response.ok || !data || typeof data !== "object") {
            if (!data) return serverIsDown();
            return Response.redirect(
                `${RESULT_URL}?error=${encodeURIComponent(data.detail || "unknown")}`,
                303
            );
        }
        /* Every file goes in before the outcome: a share sheet only carries a handful, and
           saying "saved" while the next one is still uploading would be a lie. */
        if (data.status !== "exists") saved += 1;
        last = data;
    }

    return outcome({ ...last, status: saved ? "uploaded" : "exists" });
}

/* The outcome page's parameters, from what the server answered */
function outcome(data) {
    const params = new URLSearchParams({ status: data.status || "added" });
    if (data.pin_id) params.set("pin", data.pin_id);
    if (data.size) params.set("size", data.size);
    return Response.redirect(`${RESULT_URL}?${params.toString()}`, 303);
}

/* The outcome page is rendered by the server, and the server is exactly what is missing:
   answer with a page of our own instead of redirecting into a Traefik error. */
function serverIsDown() {
    const html =
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">' +
        '<meta name="viewport" content="width=device-width, initial-scale=1">' +
        "<title>PinSaver</title></head>" +
        '<body style="font:16px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;padding:24px;max-width:520px">' +
        '<h1 style="font-size:20px">PinSaver server is not answering</h1>' +
        "<p>The pin was not saved. Check that the machine with the archive is on, then share again.</p>" +
        "</body></html>";

    return new Response(html, {
        status: 503,
        headers: { "Content-Type": "text/html; charset=utf-8" }
    });
}
