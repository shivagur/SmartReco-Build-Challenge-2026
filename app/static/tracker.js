(function () {
    const body = document.body;
    if (body.dataset.authenticated !== "true") return;

    const queue = [];
    const batchSize = 10;
    const flushDelayMs = 5000;
    const startedAt = Date.now();
    let flushTimer = null;
    let timeRecorded = false;

    function eventPayload(eventType, details) {
        return Object.assign({
            event_type: eventType,
            product_id: body.dataset.productId ? Number(body.dataset.productId) : null,
            search_query: null,
            duration_seconds: null,
            metadata: {},
        }, details || {});
    }

    function scheduleFlush() {
        if (flushTimer !== null) return;
        flushTimer = window.setTimeout(function () {
            flushTimer = null;
            flush(false);
        }, flushDelayMs);
    }

    function track(eventType, details) {
        queue.push(eventPayload(eventType, details));
        if (queue.length >= batchSize) flush(false);
        else scheduleFlush();
    }

    function flush(useBeacon) {
        if (!queue.length) return;
        const events = queue.splice(0, queue.length);
        const bodyData = JSON.stringify({ events: events });

        if (useBeacon && navigator.sendBeacon) {
            const accepted = navigator.sendBeacon(
                "/api/events",
                new Blob([bodyData], { type: "application/json" })
            );
            if (accepted) return;
        }

        fetch("/api/events", {
            method: "POST",
            body: bodyData,
            headers: { "Content-Type": "application/json" },
            credentials: "same-origin",
            keepalive: true,
        }).catch(function () {
            // Tracking must never interrupt the user's browsing experience.
        });
    }

    window.SmartRecoTracker = { track: track, flush: function () { flush(false); } };

    track("page_view", { metadata: { path: window.location.pathname } });

    if (body.dataset.productId) {
        track("product_view");
    }

    const searchQuery = body.dataset.searchQuery;
    if (searchQuery) {
        track("search", { search_query: searchQuery });
    }

    document.addEventListener("click", function (event) {
        const target = event.target.closest("[data-track]");
        if (!target) return;
        const productId = target.dataset.productId ? Number(target.dataset.productId) : null;
        track(target.dataset.track, { product_id: productId, metadata: { label: target.textContent.trim() } });
    });

    function recordTimeSpent() {
        if (timeRecorded) return;
        timeRecorded = true;
        const seconds = Math.round((Date.now() - startedAt) / 1000);
        if (seconds > 0) track("time_spent", { duration_seconds: seconds });
        flush(true);
    }

    window.addEventListener("pagehide", recordTimeSpent);
    document.addEventListener("visibilitychange", function () {
        if (document.visibilityState === "hidden") recordTimeSpent();
    });
})();
