/*****************************************************************************
**  ServiceReminder.qml  —  service-due banner for GARW IC7 dashes
**
**  Reads the service list GARW Genie saves to the unit (/opt/IC7/service.txt)
**  and, once the odometer is known after the dash loads (ignition-on), shows
**  each item that is due by distance as a banner across the top for a few
**  seconds: overdue items first (red), then due soon (amber), nearest first.
**  Distance only: the IC7 has no clock, so the date rules (oil every 6 months,
**  brake fluid, tire age) are left to GARW Genie.
**
**  Use: put this file next to the dash's <Name>.qml (same folder) and add,
**  inside the dash's root item, last so it draws on top:
**
**      ServiceReminder {
**          anchors.fill: parent
**          odometerKm: root.odometer      // the dash's odometer, in km
**      }
**
**  Plain QtQuick 2.7 + the IC7's FileIO (Qt 5.12 safe: var, no let / arrows).
**  For a service icon of your own, bind to dueCount / overdueCount / firstDue.
*****************************************************************************/
import QtQuick 2.7
import FileIO 1.0

Item {
    id: svc

    // ---- set by the dash
    property real   odometerKm: 0                  // the odometer, km (wait: nothing is shown until it is > 0)
    property string path: "/opt/IC7/service.txt"   // written by GARW Genie
    property int    showMs: 6000                   // each banner stays this long
    property int    waitMs: 30000                  // give up if the odometer hasn't arrived by then
    property string fontFamily: ""                 // the dash's font, if it loads one
    property bool   active: true                   // false: never check or show

    // ---- read by the dash (e.g. to light its own service icon)
    property int    dueCount: 0                    // overdue + due soon
    property int    overdueCount: 0
    property string firstDue: ""                   // the most urgent one, as shown in the banner

    property var    queue: []                      // [{text, overdue}]
    property int    showing: -1
    property bool   checked: false

    FileIO {
        id: file
        source: svc.path
        onError: console.log("ServiceReminder: " + msg)
    }

    // IC7 FileIO returns one line per open: re-open before every line.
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

    function fmt(n) {                              // 1234 -> "1,234"
        var s = String(Math.round(Math.abs(n))), out = "";
        while (s.length > 3) { out = "," + s.slice(s.length - 3) + out; s = s.slice(0, s.length - 3); }
        return s + out;
    }

    // The items due by distance, most urgent first: [{text, overdue, left}]
    function readDue(odoKm) {
        var units = "mi", items = [], i, line;
        for (i = 0; i < 200; i++) {
            line = rline(i);
            if (line === "") break;                // end of file (the file has no blank lines)
            line = line.replace(/\x1e/g, "").trim();
            if (line.charAt(0) === "#") continue;
            if (line.indexOf("|") < 0) {
                var kv = line.split("=");
                if (kv.length === 2 && kv[0].trim().toLowerCase() === "units") units = kv[1].trim().toLowerCase() === "km" ? "km" : "mi";
                continue;
            }
            items.push(line.split("|"));
        }
        var odo = units === "km" ? odoKm : odoKm / 1.609344;
        var out = [];
        for (i = 0; i < items.length; i++) {
            var f = items[i], name = String(f[0] || "").trim();
            var done = num(f[1]), every = num(f[3]), warn = num(f[5]);
            if (name === "" || isNaN(done) || isNaN(every) || every <= 0) continue;   // no distance rule
            if (isNaN(warn)) warn = 0;
            var left = done + every - odo;
            if (left <= 0)
                out.push({ text: name + " \u2014 overdue by " + fmt(-left) + " " + units, overdue: true, left: left });
            else if (left <= warn)
                out.push({ text: name + " \u2014 due in " + fmt(left) + " " + units, overdue: false, left: left });
        }
        out.sort(function (a, b) { return a.left - b.left; });      // overdue (negative) first, then nearest
        return out;
    }

    function check() {
        if (checked || !active) return;
        checked = true;
        var due = readDue(odometerKm);
        var n = 0;
        for (var i = 0; i < due.length; i++) if (due[i].overdue) n++;
        queue = due;
        firstDue = due.length ? due[0].text : "";
        overdueCount = n;
        dueCount = due.length;
        if (due.length) { showing = 0; hideTimer.restart(); }
    }

    // wait for the odometer after the dash loads, then check once
    Timer {
        id: waitTimer
        interval: 1000; repeat: true; running: svc.active && !svc.checked
        property int waited: 0
        onTriggered: {
            waited += interval;
            if (svc.odometerKm > 0) svc.check();
            else if (waited >= svc.waitMs) { svc.checked = true; running = false; }
        }
    }
    Timer {
        id: hideTimer
        interval: svc.showMs
        onTriggered: {
            if (svc.showing + 1 < svc.queue.length) { svc.showing += 1; restart(); }
            else svc.showing = -1;
        }
    }

    Rectangle {
        id: banner
        visible: svc.showing >= 0 && svc.showing < svc.queue.length
        property bool overdue: visible && svc.queue[svc.showing].overdue
        anchors.top: parent.top
        anchors.topMargin: 14
        anchors.horizontalCenter: parent.horizontalCenter
        width: Math.min(parent.width - 40, 760)
        height: 62
        radius: 8
        color: "#e6101318"
        border.color: overdue ? "#ff4d4d" : "#ffb020"
        border.width: 2

        Rectangle {                                // colour bar on the left
            width: 10; radius: 4
            anchors.left: parent.left; anchors.top: parent.top; anchors.bottom: parent.bottom
            anchors.margins: 6
            color: banner.overdue ? "#ff4d4d" : "#ffb020"
        }
        Text {
            id: msgText
            anchors.left: parent.left; anchors.leftMargin: 28
            anchors.right: count.left; anchors.rightMargin: 10
            anchors.verticalCenter: parent.verticalCenter
            elide: Text.ElideRight
            color: "#ffffff"
            font.pixelSize: 22
            font.bold: true
            // the dash's font when it gives one (an empty family would pick an arbitrary fallback)
            Component.onCompleted: if (svc.fontFamily !== "") font.family = svc.fontFamily
            text: (banner.overdue ? "SERVICE DUE  " : "SERVICE  ") + (banner.visible ? svc.queue[svc.showing].text : "")
        }
        Text {
            id: count
            visible: svc.queue.length > 1
            anchors.right: parent.right; anchors.rightMargin: 14
            anchors.verticalCenter: parent.verticalCenter
            color: "#9aa3b2"
            font.pixelSize: 16
            text: (svc.showing + 1) + "/" + svc.queue.length
        }
    }
}
