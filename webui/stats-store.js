import { createStore } from "/js/AlpineStore.js";
import { callJsonApi } from "/js/api.js";
import { toastFrontendError } from "/components/notifications/notification-store.js";

export const store = createStore("autodreamStats", {
    data: null,
    loading: false,
    requestId: 0,

    async load(projectName = "", agentProfile = "") {
        const requestId = ++this.requestId;
        this.loading = true;
        this.data = null;
        try {
            const data = await callJsonApi("/plugins/autodream/stats", {
                project_name: projectName,
                agent_profile: agentProfile,
            });
            if (requestId === this.requestId) this.data = data;
        } catch (error) {
            if (requestId === this.requestId) {
                toastFrontendError(error?.message || "Could not load dream statistics", "AutoDream");
            }
        } finally {
            if (requestId === this.requestId) this.loading = false;
        }
    },

    get stats() { return this.data?.stats || {}; },
    get last() { return this.stats.last_run || {}; },
    // What stands between now and the next dream, from the settings as currently edited.
    status(config, pluginStatus) {
        if (this.loading) return "Loading…";
        if (!this.data) return "Unavailable";
        if (this.data.running) return "Dreaming…";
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
    cleanup() { this.requestId++; },
});
