This is a custom dash design for the GARW IC7.  Learn more about how to install this dash and discover other dash designs at the GARW discord:  https://discord.gg/wXceyn9BMZ

ServiceDash shows your car's service reminders on the IC7: every item in the service list GARW Genie saves to the unit, most urgent first. Items due by distance are worked out live from the odometer and show overdue (red), due soon (amber) or OK (green), with a bar for how much of the interval is used. Items due by date (oil every 6 months, brake & clutch fluid, coolant, tire age) show the month they're due; the IC7 has no clock, so GARW Genie's Service tab checks those against today's date.

Keep the list in GARW Genie → Service → Save to GARW (it writes /opt/IC7/service.txt). The dash reads it when it loads and every 30 seconds, so a save shows up without a restart. Up / Down on the D-pad scroll the list when it's longer than the screen. With the car stopped (speed 0), the indicator stalk scrolls too, one row per flash: right signal up, left signal down — handy in the garage. It never scrolls while moving, and hazards don't scroll. The turn arrows show in the bottom corners, in sync with the bulbs, since this screen hides the IC7's own warning-light bar. Miles or kilometres follow the units set in GARW Genie. Please leave feedback for additional features. Enjoy!

## Banner mode: service reminders in another dash

To get the reminders on any other dash without switching to this one, use `ServiceReminder.qml` (included here). It reads the same `/opt/IC7/service.txt` once the odometer is known after the dash loads, and shows each item due by distance as a banner across the top for 6 seconds: overdue first (red), then due soon (amber). The dash looks the same until something is due, and its gauges stay visible underneath.

1. Copy `ServiceReminder.qml` into your dash's folder, next to `<YourDash>.qml`.
2. Add it as the **last** item inside your dash's root item, so it draws on top:

```qml
ServiceReminder {
    anchors.fill: parent
    odometerKm: d ? (d.odometer0data / 10) : 0   // the odometer in km (rpmtest.odometer0data is tenths of a km)
    fontFamily: ff                              // your dash's loaded font; leave this line out if it has none
}
```

If your dash already has an odometer property in km (GTDash: `root.odometer`), use `odometerKm: root.odometer`. Set `fontFamily` to a font your dash loads with FontLoader: the IC7 falls back to a serif font otherwise.

Optional settings and outputs:

| Property | Default | What it does |
|---|---|---|
| `showMs` | 6000 | How long each banner stays, in ms |
| `waitMs` | 30000 | Give up if the odometer hasn't arrived by then, in ms |
| `active` | true | `false` turns the banner off (e.g. from a dash setting) |
| `path` | `/opt/IC7/service.txt` | The service list GARW Genie writes |
| `dueCount` | (read) | Overdue + due soon, e.g. to light your dash's own service icon |
| `overdueCount` | (read) | Overdue items only |
| `firstDue` | (read) | The most urgent item's text, as shown in the banner |

For example, to light a service telltale only when something is due:

```qml
ServiceReminder { id: svc; anchors.fill: parent; odometerKm: root.odometer }
Image { source: "assets/service.png"; visible: svc.dueCount > 0 }
```

The banner checks once each time the dash loads (ignition-on). Date rules aren't shown on the IC7, which has no clock; GARW Genie's Service tab checks those.
