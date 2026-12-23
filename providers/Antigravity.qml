import QtQuick
import Quickshell
import Quickshell.Io

Item {
    id: root
    visible: false

    property string providerId: "antigravity"
    property string providerName: "Antigravity"
    property var settings: ({})
    property bool enabled: true
    property bool ready: false
    property bool refreshing: false
    property bool active: false
    property string activeStatus: "Idle"
    property bool hasActiveSession: false
    property string usageStatusText: ""
    property string authHelpText: ""
    property string currentModel: ""
    property string tierLabel: "Google DeepMind"
    property string updatedAt: ""
    property double lastUpdatedMs: 0
    property string quotaUpdatedAt: ""
    property double lastFullRefreshMs: 0

    property int todayPrompts: 0
    property int todaySessions: 0
    property int todaySteps: 0
    property double todayTotalTokens: 0
    property double todayInputTokens: 0
    property double todayOutputTokens: 0
    property double todayCacheReadTokens: 0
    property var todayTokensByModel: ({})

    property double weekTotalTokens: 0
    property double weekInputTokens: 0
    property double weekOutputTokens: 0
    property double weekCacheReadTokens: 0

    property double totalTokens: 0
    property double totalInputTokens: 0
    property double totalOutputTokens: 0
    property double totalCacheReadTokens: 0

    property var recentDays: []
    property int totalPrompts: 0
    property int totalSessions: 0
    property int totalSteps: 0

    property var activeSessions: []
    property var recentSessions: []
    property var toolUsage: ({})
    property var modelUsage: ({})
    property var limits: []
    property var quotaGroups: []
    property var tokenGroups: []
    property var modelList: []
    property var recentWorkspaces: []

    property bool hasLocalStats: false

    readonly property string scannerScriptPath: pathFromUrl(Qt.resolvedUrl("../scripts/antigravity_usage_scanner.py"))

    function pathFromUrl(url) {
        var value = String(url || "")
        if (value.indexOf("file://") === 0)
            return decodeURIComponent(value.substring(7))
        return value
    }

    property double refreshStartTime: 0
    readonly property int maxScannerOutputChars: 524288
    readonly property int maxScannerStderrChars: 8192
    readonly property int scannerTimeoutMs: 25000
    property var stdoutChunks: []
    property int stdoutChars: 0
    property bool stdoutOverflow: false
    property var stderrChunks: []
    property int stderrChars: 0
    property bool scannerTimedOut: false

    Timer {
        id: minRefreshDurationTimer
        interval: 800
        repeat: false
        onTriggered: root.refreshing = false
    }

    Timer {
        id: scannerTimeoutTimer
        interval: root.scannerTimeoutMs
        repeat: false
        onTriggered: {
            if (scanner.running) {
                root.scannerTimedOut = true
                root.stdoutChunks = []
                root.stdoutChars = 0
                scanner.running = false
                console.warn("antigravity-usage/scanner", "Scanner timed out after " + root.scannerTimeoutMs + "ms")
            }
        }
    }

    Process {
        id: scanner
        running: false
        command: []

        // Empty splitMarker disables delimiter-wait buffering so size guards apply
        // immediately on every raw pipe read chunk.
        stdout: SplitParser {
            splitMarker: ""
            onRead: function(data) {
                if (root.stdoutOverflow || root.scannerTimedOut)
                    return
                var chunk = String(data)
                var nextLen = root.stdoutChars + chunk.length
                if (nextLen > root.maxScannerOutputChars) {
                    root.stdoutOverflow = true
                    root.stdoutChunks = []
                    root.stdoutChars = 0
                    scanner.running = false
                    console.warn("antigravity-usage/scanner", "Scanner output exceeded " + root.maxScannerOutputChars + " chars; aborted")
                    return
                }
                root.stdoutChunks.push(chunk)
                root.stdoutChars = nextLen
            }
        }

        stderr: SplitParser {
            splitMarker: ""
            onRead: function(data) {
                if (root.stderrChars >= root.maxScannerStderrChars)
                    return
                var chunk = String(data)
                var remaining = root.maxScannerStderrChars - root.stderrChars
                if (chunk.length > remaining)
                    chunk = chunk.substring(0, remaining)
                root.stderrChunks.push(chunk)
                root.stderrChars += chunk.length
            }
        }

        onExited: function(exitCode, exitStatus) {
            scannerTimeoutTimer.stop()
            var output = (!root.stdoutOverflow && !root.scannerTimedOut) ? root.stdoutChunks.join("") : ""
            var errText = root.stderrChunks.join("").trim()
            var overflowed = root.stdoutOverflow
            var timedOut = root.scannerTimedOut

            root.stdoutChunks = []
            root.stdoutChars = 0
            root.stderrChunks = []
            root.stderrChars = 0
            root.stdoutOverflow = false
            root.scannerTimedOut = false

            if (errText !== "")
                console.warn("antigravity-usage/scanner", errText)

            var elapsed = Date.now() - root.refreshStartTime
            if (elapsed < 800) {
                minRefreshDurationTimer.interval = Math.max(50, 800 - elapsed)
                minRefreshDurationTimer.restart()
            } else {
                root.refreshing = false
            }

            if (overflowed) {
                if (!root.ready) {
                    root.usageStatusText = "Scanner output limit exceeded"
                    root.authHelpText = "Scanner output exceeded the safety size limit."
                }
                return
            }

            if (timedOut) {
                if (!root.ready) {
                    root.usageStatusText = "Scanner timed out"
                    root.authHelpText = "Usage refresh timed out."
                }
                return
            }

            if (exitCode === 0 && output.trim() !== "") {
                root.applyUsage(output)
            } else if (exitCode !== 0 && !root.ready) {
                root.usageStatusText = "Scanner error (exit " + exitCode + ")"
                root.authHelpText = "The usage scanner exited with an error. Check that python3 is installed."
            }
        }
    }

    function boundedArray(value, maxItems) {
        return Array.isArray(value) ? value.slice(0, maxItems) : []
    }

    function applyUsage(content) {
        try {
            var raw = String(content || "{}")
            if (raw.length > root.maxScannerOutputChars) {
                console.warn("antigravity-usage", "Refusing oversized scanner payload:", raw.length)
                return
            }
            var data = JSON.parse(raw)
            if (!data || typeof data !== "object" || (!data.ready && data.schemaVersion === undefined))
                return

            root.ready = true
            root.active = data.active === true
            root.activeStatus = data.activeStatus || (data.active ? "Active" : "Idle")
            root.hasActiveSession = data.hasActiveSession === true
            root.hasLocalStats = data.hasLocalStats !== false
            root.tierLabel = data.tierLabel || "Google DeepMind"
            root.currentModel = data.currentModel || ""

            root.todayPrompts = Math.max(0, Number(data.todayPrompts || 0))
            root.todaySessions = Math.max(0, Number(data.todaySessions || 0))
            root.todaySteps = Math.max(0, Number(data.todaySteps || 0))
            root.todayTotalTokens = Math.max(0, Number(data.todayTotalTokens || 0))
            root.todayInputTokens = Math.max(0, Number(data.todayInputTokens || 0))
            root.todayOutputTokens = Math.max(0, Number(data.todayOutputTokens || 0))
            root.todayCacheReadTokens = Math.max(0, Number(data.todayCacheReadTokens || 0))
            root.todayTokensByModel = data.todayTokensByModel || ({})

            root.weekTotalTokens = Math.max(0, Number(data.weekTotalTokens || 0))
            root.weekInputTokens = Math.max(0, Number(data.weekInputTokens || 0))
            root.weekOutputTokens = Math.max(0, Number(data.weekOutputTokens || 0))
            root.weekCacheReadTokens = Math.max(0, Number(data.weekCacheReadTokens || 0))

            root.totalTokens = Math.max(0, Number(data.totalTokens || 0))
            root.totalInputTokens = Math.max(0, Number(data.totalInputTokens || 0))
            root.totalOutputTokens = Math.max(0, Number(data.totalOutputTokens || 0))
            root.totalCacheReadTokens = Math.max(0, Number(data.totalCacheReadTokens || 0))

            root.recentDays = root.boundedArray(data.recentDays, 7)
            root.totalPrompts = Math.max(0, Number(data.totalPrompts || 0))
            root.totalSessions = Math.max(0, Number(data.totalSessions || 0))
            root.totalSteps = Math.max(0, Number(data.totalSteps || 0))

            root.activeSessions = root.boundedArray(data.activeSessions, 20)
            root.recentSessions = root.boundedArray(data.recentSessions, 10)
            root.toolUsage = data.toolUsage || ({})
            root.modelUsage = data.modelUsage || ({})
            root.modelList = root.boundedArray(data.modelList, 50)
            root.limits = root.boundedArray(data.limits, 50)
            root.quotaGroups = root.boundedArray(data.quotaGroups, 10)
            root.tokenGroups = root.boundedArray(data.tokenGroups, 10)
            root.recentWorkspaces = root.boundedArray(data.recentWorkspaces, 10)

            root.usageStatusText = data.usageStatusText || ""
            root.authHelpText = data.authHelpText || ""
            root.updatedAt = data.updatedAt || ""
            root.lastUpdatedMs = Date.now()
            root.quotaUpdatedAt = data.quotaUpdatedAt || ""
            root.lastFullRefreshMs = Number(data.lastFullRefreshMs || data.quotaUpdatedMs || 0)
        } catch (e) {
            root.usageStatusText = "Scanner error"
            root.authHelpText = String(e)
            console.error("antigravity-usage", "Failed to parse scanner output:", e)
        }
    }

    function refresh(force) {
        if (scanner.running)
            return

        minRefreshDurationTimer.stop()
        root.stdoutChunks = []
        root.stdoutChars = 0
        root.stdoutOverflow = false
        root.stderrChunks = []
        root.stderrChars = 0
        root.scannerTimedOut = false
        root.refreshStartTime = Date.now()
        root.refreshing = true
        var cmd = ["python3", root.scannerScriptPath]
        if (force === true) {
            cmd.push("--force")
        }

        var enableAlerts = (root.settings && root.settings.enableQuotaAlerts !== undefined) ? Boolean(root.settings.enableQuotaAlerts) : true
        if (enableAlerts) {
            var thresholdPct = (root.settings && root.settings.quotaAlertThreshold !== undefined) ? Number(root.settings.quotaAlertThreshold) : 15
            cmd.push("--notify-low-quota", String(thresholdPct || 15))
        }

        scanner.command = cmd
        scannerTimeoutTimer.restart()
        scanner.running = true
    }
}
