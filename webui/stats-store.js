import { createStore } from "/js/AlpineStore.js";
import { callJsonApi } from "/js/api.js";
import { toastFrontendError } from "/components/notifications/notification-store.js";

// Where the title, the moon and the refresh button sit, in percent of the sky. No star goes there.
const MOON = { x: 80, y: 46 };
const taken = (x, y) =>
    (x < 46 && y < 58) || (Math.abs(x - MOON.x) < 9 && Math.abs(y - MOON.y) < 36) || (x > 90 && y < 30);

function seeded(text) {
    let state = 2166136261;
    for (const char of text) state = Math.imul(state ^ char.codePointAt(0), 16777619);
    return () => {
        state = Math.imul(state ^ (state >>> 15), state | 1);
        state ^= state + Math.imul(state ^ (state >>> 7), state | 61);
        return ((state ^ (state >>> 14)) >>> 0) / 4294967296;
    };
}

// One star per memory file, placed from its name so a memory keeps its place in the sky.
function buildSky(memories) {
    const stars = [];
    const links = [];
    const apart = (a, b) => Math.hypot((a.x - b.x) * 5, a.y - b.y);
    for (const memory of [...memories].sort((a, b) => a.file.localeCompare(b.file))) {
        const random = seeded(memory.file);
        let spot = null;
        for (let attempt = 0; attempt < 24; attempt++) {
            const candidate = { x: 4 + random() * 92, y: 9 + random() * 66 };
            if (taken(candidate.x, candidate.y)) continue;
            spot = candidate;
            if (stars.every((star) => apart(star, spot) > 16)) break;
        }
        if (!spot) continue;
        const star = {
            ...memory, ...spot,
            rule: memory.file.endsWith(".promptinclude.md"),
            size: 3 + Math.round(random() * 4),
            delay: (random() * 3.2).toFixed(2),
        };
        const nearest = stars.reduce((best, other) => (!best || apart(other, star) < apart(best, star) ? other : best), null);
        if (nearest && apart(nearest, star) < 55) links.push([nearest, star]);
        stars.push(star);
    }
    return { stars, links };
}

export const store = createStore("autodreamStats", {
    data: null,
    loading: false,
    requestId: 0,
    timer: 0,
    sky: { stars: [], links: [] },
    box: [0, 0],
    named: null,
    shown: { dreams: 0, memories: 0, tidied: 0 },

    // A quiet load keeps what is on screen while it runs: refresh, polling and "Dream now" use it.
    async load(projectName = "", agentProfile = "", quiet = false, endpoint = "stats") {
        const requestId = ++this.requestId;
        clearTimeout(this.timer);
        this.loading = true;
        if (!quiet) this.data = null;
        try {
            const data = await callJsonApi(`/plugins/autodream/${endpoint}`, {
                project_name: projectName,
                agent_profile: agentProfile,
            });
            if (requestId !== this.requestId) return;
            this.data = data;
            this.sky = buildSky(data.memories || []);
            this.count("dreams", data.stats.completed_dreams || 0);
            this.count("memories", data.memory_file_count || 0);
            this.count("tidied", data.stats.removed_memories || 0);
            // While a dream runs, look again every few seconds so the sky shows it finish.
            if (data.running) this.timer = setTimeout(() => this.load(projectName, agentProfile, true), 4000);
        } catch (error) {
            if (requestId === this.requestId) {
                toastFrontendError(error?.message || "Could not load dream statistics", "AutoDream");
            }
        } finally {
            if (requestId === this.requestId) this.loading = false;
        }
    },
    dreamNow(projectName, agentProfile) {
        return this.load(projectName, agentProfile, true, "dream");
    },
    canDream(pluginStatus) {
        return !!this.data && !this.data.running && !this.loading && pluginStatus !== "disabled"
            && this.data.memorize_enabled && this.data.pending_sessions > 0;
    },

    // Numbers count up to their value once, in a second; under reduced motion they just stand.
    count(key, to) {
        const from = this.shown[key];
        if (from === to) return;
        const started = performance.now();
        const still = matchMedia("(prefers-reduced-motion: reduce)").matches;
        const step = (now) => {
            const t = still ? 1 : Math.min(1, (now - started) / 1000);
            this.shown = { ...this.shown, [key]: Math.round(from + (to - from) * (1 - (1 - t) ** 3)) };
            if (t < 1) requestAnimationFrame(step);
        };
        step(started);
    },

    get stats() { return this.data?.stats || {}; },
    get last() { return this.stats.last_run || {}; },
    get entry() { return (this.data?.last_summary || "").split(" | ").filter(Boolean); },
    // The constellation, in the pixels of the sky as it is drawn now.
    get lines() {
        const [w, h] = this.box;
        return this.sky.links.map(([a, b]) =>
            `M${(a.x * w / 100).toFixed(1)} ${(a.y * h / 100).toFixed(1)}L${(b.x * w / 100).toFixed(1)} ${(b.y * h / 100).toFixed(1)}`
        ).join("");
    },
    // The moon fills as the wait between dreams passes, and is full when a dream may start.
    phase(config) {
        if (!this.data) return 0;
        const last = this.data.last_attempt_at;
        const hours = config.min_hours || 0;
        if (this.data.running || !last || hours <= 0) return 1;
        return Math.min(1, (Date.now() - new Date(last)) / 36e5 / hours);
    },
    moon(config) {
        const lit = Math.max(.12, this.phase(config));
        return `M50 10A40 40 0 0 1 50 90A${(40 * Math.abs(1 - 2 * lit)).toFixed(1)} 40 0 0 ${lit < .5 ? 0 : 1} 50 10Z`;
    },
    // What stands between now and the next dream, from the settings as currently edited.
    status(config, pluginStatus) {
        if (!this.data) return this.loading ? "Loading…" : "Unavailable";
        if (this.data.running) return "Dreaming";
        if (pluginStatus === "disabled") return "Off";
        if (!this.data.memorize_enabled) return "Needs memory auto-memorize";
        const waits = [];
        const last = this.data.last_attempt_at;
        const hours = last ? (config.min_hours || 0) - (Date.now() - new Date(last)) / 36e5 : 0;
        if (hours > 0) waits.push(`in ${this.duration(hours * 3600)}`);
        const chats = Math.max(1, config.min_sessions || 0) - this.data.pending_sessions;
        if (chats > 0) waits.push(`after ${chats} more ${chats === 1 ? "chat" : "chats"}`);
        return waits.length ? `Next dream ${waits.join(", ")}` : "Dreams after your next reply";
    },
    get lastDream() {
        if (!this.data) return "—";
        const when = this.last.finished_at || this.data.last_dream_at;
        if (!when) return "Not yet";
        const outcome = ({ updated: "memories updated", noop: "no changes", failed: "failed" })[this.last.status];
        return new Date(when).toLocaleString() + (outcome ? ` · ${outcome}` : "");
    },
    number(value) { return this.data ? Number(value || 0).toLocaleString() : "—"; },
    duration(value) {
        if (value == null) return "—";
        const seconds = Math.round(value);
        if (seconds < 60) return `${seconds}s`;
        if (seconds < 3600) return `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
        return `${Math.floor(seconds / 3600)}h ${Math.floor((seconds % 3600) / 60)}m`;
    },
    cleanup() {
        this.requestId++;
        clearTimeout(this.timer);
    },
});
