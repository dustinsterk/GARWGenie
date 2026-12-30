/*****************************************************************************
**  ServiceDash.qml  —  service reminders as a dash of its own (SINGLE FILE)
**
**  Shows the service list GARW Genie saves to the unit (/opt/IC7/service.txt):
**  every item with how far it is from due, most urgent first. Distance rules
**  are worked out live from the odometer: overdue (red), due soon (amber), OK
**  (green), with a bar for how much of the interval is used. The IC7 has no
**  clock, so date rules (oil every 6 months, brake fluid, tire age) show the
**  month they're due rather than a status — GARW Genie checks those. One-off
**  jobs (a last done but no interval) show as "Done · no repeat".
**
**  Order: overdue, due soon, OK (distance left), then — until the odometer
**  arrives — distance items by the reading they're due at, date-only items by
**  the month they're due, one-off jobs newest first, items not set up.
**
**     Up / Down           scroll the list (when it's longer than the screen)
**     Right / left signal scroll up / down — only when the car is stopped
**                         (speed 0), one row per flash: in the garage, the
**                         indicator stalk scrolls without touching the D-pad.
**                         Hazards (both flashing) don't scroll. The turn
**                         arrows show in the footer corners, in sync with the
**                         bulbs (the same input handling as GTDash).
**
**  Read from rpmtest.inputsdata (udp_packetdata fallback), polled:
**     D-pad up 0x20  down 0x2000 · indicators left 0x40  right 0x80
**
**  Keep the list in GARW Genie → Service tab → Save to GARW. The dash reads
**  the file at load and again every 30 s, so a save shows up without a restart.
**
**  IC7 notes (as GTDash): fonts are bundled and loaded with FontLoader (the
**  unit falls back to a serif otherwise); FileIO reads one line per open, so
**  every line is opened, read and closed; inputs are polled because some
**  backends don't signal inputsdata changes; no Canvas — plain Rectangles and
**  Text only. Sets DISABLE_WARNING_OVERLAY so the firmware's telltale bar
**  doesn't cover the list. Plain QtQuick 2.7 + FileIO (Qt 5.12 safe: var, no let / arrows).
*****************************************************************************/
import QtQuick 2.7
import FileIO 1.0

Item {
    id: root
    width: 800; height: 480

    // ---- data interface (real rpmtest field names) --------------------------
    property var  d: (typeof rpmtest !== 'undefined') ? rpmtest : null
    property real odometerKm: d ? (d.odometer0data / 10) : 0     // km
    property real speed: d ? d.speeddata : 0                     // km/h
    property int  inputs: d ? d.inputsdata : 0
    property string path: "/opt/IC7/service.txt"                 // written by GARW Genie

    // ---- the list, as read from the file -------------------------------------
    property string units: "mi"
    property var    items: []          // parsed lines: {name, done, every, warn, doneDate, months, dot}
    property bool   haveFile: false
    property real   odo: units === "km" ? odometerKm : odometerKm / 1.609344
    property bool   odoKnown: odometerKm > 0
    property var    rows: buildRows(items, odo, odoKnown)        // what the list shows, most urgent first
    property int    overdueCount: 0
    property int    soonCount: 0

    // ---- palette -------------------------------------------------------------
    readonly property color cBg:     "#0b0f17"
    readonly property color cPanel:  "#121826"
    readonly property color cLine:   "#1f2738"
    readonly property color cText:   "#e8edf5"
    readonly property color cMuted:  "#8a94a8"
    readonly property color cRed:    "#ff4d4d"
    readonly property color cAmber:  "#ffb020"
    readonly property color cGreen:  "#3ddc84"
    readonly property color cBlue:   "#4da3ff"

    FontLoader { id: fontR; source: "assets/DejaVuSans.ttf" }
    FontLoader { id: fontB; source: "assets/DejaVuSans-Bold.ttf" }
    readonly property string ff:  fontR.status === FontLoader.Ready ? fontR.name : ""
    readonly property string ffb: fontB.status === FontLoader.Ready ? fontB.name : ff

    // ---- reading the file (IC7 FileIO: one line per open) --------------------
    FileIO { id: file; source: root.path }

    function rline(i) {
        var s = "";
        try { file.openforreading(); s = file.readopenfile(i); file.close(); } catch (e) { s = ""; }
        return (s === undefined || s === null) ? "" : String(s);
    }
    function num(s) {
        var t = String(s === undefined ? "" : s).replace(/,/g, "").trim();
        if (t === "") return NaN;
        var v = Number(t);
        return isFinite(v) ? v : NaN;
    }
    function ymd(s) {                              // "2026-08-01" -> {y, m, d} or null
        var m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(s || "").trim());
        return m ? { y: Number(m[1]), m: Number(m[2]), d: Number(m[3]) } : null;
    }
    function dotDate(code) {                       // tire DOT "1422" -> the Monday of week 14, 2022
        var c = String(code || "").replace(/\D/g, "");
        if (c.length < 4) return null;
        c = c.slice(c.length - 4);
        var wk = Number(c.slice(0, 2)), yr = 2000 + Number(c.slice(2));
        if (wk < 1 || wk > 53) return null;
        var jan4 = new Date(yr, 0, 4);
        var monday = new Date(yr, 0, 4 - ((jan4.getDay() + 6) % 7) + (wk - 1) * 7);
        return { y: monday.getFullYear(), m: monday.getMonth() + 1, d: monday.getDate() };
    }
    function load() {
        var u = "mi", out = [], i, line, any = false;
        for (i = 0; i < 200; i++) {
            line = rline(i);
            if (line === "") break;                // end of file (the file has no blank lines)
            any = true;
            line = line.replace(/\x1e/g, "").trim();
            if (line.charAt(0) === "#") continue;
            if (line.indexOf("|") < 0) {
                var kv = line.split("=");
                if (kv.length === 2 && kv[0].trim().toLowerCase() === "units") u = kv[1].trim().toLowerCase() === "km" ? "km" : "mi";
                continue;
            }
            var f = line.split("|");
            var name = String(f[0] || "").trim();
            if (name === "") continue;
            out.push({ name: name, done: num(f[1]), doneDate: ymd(f[2]), every: num(f[3]), months: num(f[4]),
                       warn: num(f[5]), dot: dotDate(f[7]) });
        }
        haveFile = any;
        units = u;
        items = out;
    }

    // ---- what each row shows -------------------------------------------------
    property var monthNames: ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    function fmt(n) {                              // 1234 -> "1,234"
        var s = String(Math.round(Math.abs(n))), out = "";
        while (s.length > 3) { out = "," + s.slice(s.length - 3) + out; s = s.slice(0, s.length - 3); }
        return s + out;
    }
    function addMonths(dt, n) {
        var m = dt.m - 1 + n;
        return { y: dt.y + Math.floor(m / 12), m: (m % 12 + 12) % 12 + 1 };
    }
    function buildRows(list, odoNow, known) {
        var out = [], over = 0, soon = 0;
        for (var i = 0; i < list.length; i++) {
            var it = list[i];
            var byOdo = !isNaN(it.done) && !isNaN(it.every) && it.every > 0;
            var since = it.dot || it.doneDate;             // a tire's age counts from its DOT date
            var byDate = since !== null && !isNaN(it.months) && it.months > 0;
            var r = { name: it.name, state: "none", rank: 4, left: 1e12, frac: -1, status: "", detail: "" };
            var every = [];
            if (byOdo) every.push(fmt(it.every) + " " + units);
            if (byDate) every.push(it.months + " months");
            var due = [];
            if (byOdo) due.push(fmt(it.done + it.every) + " " + units);
            if (byDate) { var dd = addMonths(since, it.months); due.push(monthNames[dd.m - 1] + " " + dd.y); }
            var last = [];
            if (!isNaN(it.done)) last.push(fmt(it.done) + " " + units);
            if (it.doneDate) last.push(monthNames[it.doneDate.m - 1] + " " + it.doneDate.y);
            if (byOdo && known) {
                var left = it.done + it.every - odoNow;
                var warn = isNaN(it.warn) ? 0 : it.warn;
                r.left = left;
                r.frac = Math.max(0, Math.min(1, (odoNow - it.done) / it.every));
                if (left <= 0) { r.state = "over"; r.rank = 0; r.status = "Overdue by " + fmt(-left) + " " + units; over++; }
                else if (left <= warn) { r.state = "soon"; r.rank = 1; r.status = "Due in " + fmt(left) + " " + units; soon++; }
                else { r.state = "ok"; r.rank = 2; r.status = fmt(left) + " " + units + " left"; }
                if (byDate && r.state === "ok") r.status += "  ·  or " + due[1];   // the date rule, when distance is fine
            } else if (byOdo) {                           // no odometer yet: by the reading it's due at
                r.state = "wait"; r.rank = 3; r.left = it.done + it.every; r.status = "Due at " + due[0];
            } else if (byDate) {                          // date only: by the month it's due
                var dm = addMonths(since, it.months);
                r.state = "date"; r.rank = 4; r.left = dm.y * 12 + dm.m; r.status = "Due " + due[0];
            } else if (!isNaN(it.done) || it.doneDate) {  // a one-off job: done, nothing to repeat (newest first)
                r.state = "done"; r.rank = 5;
                r.left = it.doneDate ? -(it.doneDate.y * 10000 + it.doneDate.m * 100 + it.doneDate.d) : -it.done / 1e6;
                r.status = "Done · no repeat";
            } else {
                r.rank = 6; r.status = "Not set up — GARW Genie";
            }
            r.detail = (every.length ? "Every " + every.join(" or ") : "")
                     + (last.length ? (every.length ? "  ·  " : "") + "last " + last.join(", ") : "")
                     + (it.dot ? "  ·  made " + monthNames[it.dot.m - 1] + " " + it.dot.y : "");
            out.push(r);
        }
        // overdue, due soon, OK (by distance left), waiting for the odometer (by due reading), date only (by due
        // month), one-off jobs (newest first), not set up; the name breaks a tie so the order never depends on the file
        out.sort(function (a, b) {
            if (a.rank !== b.rank) return a.rank - b.rank;
            if (a.left !== b.left) return a.left - b.left;
            return a.name < b.name ? -1 : a.name > b.name ? 1 : 0;
        });
        overdueCount = over;
        soonCount = soon;
        return out;
    }
    function stateColor(s) {
        return s === "over" ? cRed : s === "soon" ? cAmber : s === "ok" ? cGreen : s === "date" ? cBlue : cMuted;
    }

    Component.onCompleted: {
        // Tell the host firmware that warnings are handled locally, so it does NOT draw its warning-light
        // (telltale) bar over this screen. Hardware-only flag (absent in the desktop sim), so the write is guarded.
        if (root.d) { try { root.d.DISABLE_WARNING_OVERLAY = "YES_WARNINGS_HANDLED_LOCALLY"; } catch (e) {} }
        load();
    }
    Timer { interval: 30000; running: true; repeat: true; onTriggered: root.load() }

    // ---- inputs: D-pad and indicators (the same sync as GTDash) ----------------------------------------
    // evalEdges() runs as soon as the unit signals a change in inputsdata / udp_packetdata, and every 30 ms as
    // well (some backends update inputsdata without a change signal). It's edge-triggered, so the two paths
    // never double-act.
    //   D-pad up / down: scroll a row.
    //   Indicators: the turn bits follow the car's flasher relay (the bulb itself). The arrows below mirror
    //   them directly — no blink timer here, so they light and darken with the bulb — and, with the car
    //   stopped (a safety lock: never while moving), each flash scrolls a row: right up, left down.
    //   Hazards (both sides lit) never scroll.
    property bool pUp: false
    property bool pDown: false
    property bool pLeftSig: false
    property bool pRightSig: false
    property bool tLeftActive: false
    property bool tRightActive: false
    property bool stopped: Math.abs(root.speed) < 0.5
    function udp() { return (root.d && root.d.udp_packetdata !== undefined) ? root.d.udp_packetdata : 0; }
    function dUp()   { return ((root.inputs & 0x20) !== 0)   || ((udp() & 0x01) !== 0); }
    function dDown() { return ((root.inputs & 0x2000) !== 0) || ((udp() & 0x02) !== 0); }
    function evalEdges() {
        var u = dUp(), dn = dDown();
        if (u && !pUp)   list.scrollBy(-1);
        if (dn && !pDown) list.scrollBy(1);
        pUp = u; pDown = dn;
        var l = (root.inputs & 0x40) !== 0, r = (root.inputs & 0x80) !== 0;
        if (root.stopped && !(l && r)) {           // hazards: both lit → no scroll
            if (r && !pRightSig) list.scrollBy(-1);
            if (l && !pLeftSig)  list.scrollBy(1);
        }
        pLeftSig = l; pRightSig = r;
        // mirror the flasher/bulb state (poll-driven; works without change signals)
        root.tLeftActive = l;
        root.tRightActive = r;
    }
    Connections {
        target: root.d
        ignoreUnknownSignals: true
        function onInputsdataChanged()     { root.evalEdges(); }
        function onUdp_packetdataChanged() { root.evalEdges(); }
    }
    Timer {
        interval: 30; running: true; repeat: true
        onTriggered: root.evalEdges()
    }

    // ---- screen ----------------------------------------------------------------
    Rectangle { anchors.fill: parent; color: root.cBg }

    // header
    Item {
        id: header
        x: 24; y: 14; width: parent.width - 48; height: 52
        Image { id: icon; source: "assets/service.png"; width: 30; height: 33; anchors.verticalCenter: parent.verticalCenter }
        Text {
            anchors.left: icon.right; anchors.leftMargin: 12; anchors.verticalCenter: parent.verticalCenter
            text: "SERVICE"; color: root.cText; font.pixelSize: 30; font.bold: true
            font.family: root.ffb; font.letterSpacing: 2
        }
        Row {
            anchors.right: parent.right; anchors.verticalCenter: parent.verticalCenter; spacing: 18
            Text {
                visible: root.overdueCount > 0; anchors.verticalCenter: parent.verticalCenter
                text: root.overdueCount + " OVERDUE"; color: root.cRed; font.pixelSize: 18; font.bold: true; font.family: root.ffb
            }
            Text {
                visible: root.soonCount > 0; anchors.verticalCenter: parent.verticalCenter
                text: root.soonCount + " DUE SOON"; color: root.cAmber; font.pixelSize: 18; font.bold: true; font.family: root.ffb
            }
            Text {
                anchors.verticalCenter: parent.verticalCenter
                text: root.odoKnown ? "ODO " + root.fmt(root.odo) + " " + root.units : "ODO —"
                color: root.cMuted; font.pixelSize: 18; font.family: root.ff
            }
        }
    }
    Rectangle { x: 24; y: 72; width: parent.width - 48; height: 1; color: root.cLine }

    // the list
    ListView {
        id: list
        objectName: "list"
        x: 24; y: 82; width: parent.width - 48; height: 360
        clip: true; interactive: false; spacing: 6
        model: root.rows
        // scroll by whole rows: the row at the top is tracked by number and the view placed on it (the list's
        // content height is only an estimate while rows are created, so stepping its contentY drifts)
        property int topIndex: 0
        readonly property int rowsShown: Math.max(1, Math.floor((height + spacing) / (58 + spacing)))
        function scrollBy(n) {
            var maxTop = Math.max(0, count - rowsShown);
            topIndex = Math.max(0, Math.min(maxTop, topIndex + n));
            positionViewAtIndex(topIndex, ListView.Beginning);
        }
        onCountChanged: if (topIndex > Math.max(0, count - rowsShown)) scrollBy(0)
        delegate: Rectangle {
            width: list.width; height: 58; radius: 6
            color: root.cPanel
            border.width: modelData.state === "over" ? 2 : 0
            border.color: root.cRed
            Rectangle {                                   // state colour bar
                width: 6; radius: 3; x: 8; y: 8; height: parent.height - 16
                color: root.stateColor(modelData.state)
            }
            Text {                                        // the name takes the room the status leaves
                x: 26; y: 7; width: parent.width - 26 - statusText.implicitWidth - 40; elide: Text.ElideRight
                text: modelData.name; color: root.cText; font.pixelSize: 21; font.bold: true; font.family: root.ffb
            }
            Text {
                x: 26; y: 34; width: 420; elide: Text.ElideRight
                text: modelData.detail; color: root.cMuted; font.pixelSize: 13; font.family: root.ff
            }
            Text {
                id: statusText
                anchors.right: parent.right; anchors.rightMargin: 16; y: 8
                text: modelData.status; color: root.stateColor(modelData.state)
                font.pixelSize: 19; font.bold: modelData.state === "over" || modelData.state === "soon"; font.family: root.ffb
            }
            Rectangle {                                   // how much of the distance interval is used
                visible: modelData.frac >= 0
                anchors.right: parent.right; anchors.rightMargin: 16; y: 38
                width: 260; height: 8; radius: 4; color: root.cLine
                Rectangle {
                    width: Math.max(8, parent.width * modelData.frac); height: parent.height; radius: 4
                    color: root.stateColor(modelData.state)
                }
            }
        }
    }

    // empty / waiting states
    Text {
        visible: root.rows.length === 0
        anchors.centerIn: list; width: list.width - 80; horizontalAlignment: Text.AlignHCenter; wrapMode: Text.WordWrap
        text: root.haveFile ? "The service list is empty.\nAdd items in GARW Genie → Service, then Save to GARW."
                            : "No service list on this unit yet.\nAdd items in GARW Genie → Service, then Save to GARW."
        color: root.cMuted; font.pixelSize: 20; font.family: root.ff; lineHeight: 1.3
    }

    // turn signals: this screen hides the firmware's telltale bar, so it shows the arrows itself (as GTDash)
    Image {   // blinking left indicator
        source: "assets/left_indicator.png"
        x: 24; y: parent.height - 33; height: 26; fillMode: Image.PreserveAspectFit
        smooth: true
        visible: root.tLeftActive
    }
    Image {   // blinking right indicator
        source: "assets/right_indicator.png"
        x: parent.width - 24 - 23; y: parent.height - 33; height: 26; fillMode: Image.PreserveAspectFit
        smooth: true
        visible: root.tRightActive
    }

    // footer
    Text {
        x: 60; y: parent.height - 30; width: parent.width - 120
        text: (root.odoKnown ? "" : "Waiting for the odometer…   ")
              + (list.contentHeight > list.height ? (root.stopped ? "▲▼ or indicators scroll   ·   " : "▲▼ scroll   ·   ") : "")
              + "Dates are checked in GARW Genie (the IC7 has no clock)"
        color: root.cMuted; font.pixelSize: 13; font.family: root.ff
    }
}
