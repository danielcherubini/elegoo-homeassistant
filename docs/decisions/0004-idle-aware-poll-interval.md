---
status: accepted
date: 2026-12-04
supersedes:
superseded-by:
---

# Idle printers are polled slowly, busy printers fast, and the idle interval is a per-printer option

**Status:** accepted

## Context

The coordinator has one cadence axis: success versus failure. A poll that works sets `update_interval` to 2 seconds; a poll that raises drops to the 30-second retry cadence #171 established. That is the right axis for a printer that is unreachable, and the wrong one for a printer that is perfectly reachable and doing nothing — an idle printer is a *success*, so it is polled every 2 seconds forever. Each of those polls is four round-trips to the printer (attributes, status, print history and the current task), and every successful poll pushes fresh state to every entity of that printer.

The database cost is what made it visible. The temperature sensors already round to two decimal places, so a nozzle cooling from 25.01 °C to 25.00 °C is a different state string, and a different state string is a new row in the HA recorder. An idle printer that drifts by hundredths of a degree therefore writes a row every 2 seconds, per sensor, all day, for a machine that is not doing anything. #470's reporter found the integration dominating their database and responded by excluding the temperature sensors from the recorder — which fixed the database and threw away the history they actually wanted.

## Decision

Busy is "the machine status is anything other than `IDLE`", and everything else is polled at the existing 2-second cadence. Unknown counts as busy: `ElegooMachineStatus.from_int` and `from_list` return `None` for an empty `CurrentStatus`, a list with more than one element, or a value outside the enum, and a printer we cannot read must not quietly be given the slow cadence — a status field we fail to parse is exactly the situation in which we most want to be asking often. A `None` status is therefore treated as busy rather than as idle.

`print_info.status` is deliberately *not* consulted. It carries terminal values (`COMPLETE`, `STOPPED`) that persist after a job ends, so a printer whose last print finished would be pinned at the busy cadence forever, which is the whole cost this decision exists to remove. `machine_status` is the field that describes what the machine is doing *now*.

The idle default is 30 seconds, chosen to match the #171 retry cadence rather than invented: it is the interval this integration already treats as acceptable for noticing a change in a printer nobody is watching, and reusing it keeps the promise made in #171's documentation ("within a minute or so") true by construction. The interval is read once per setup from the merged data/options dict and applied by the reload that saving the options already triggers, so a change takes effect without restarting Home Assistant and no listener has to be invented for it. The value is clamped to 5–3600 seconds in the coordinator as well as bounded by the form selector, because `entry.data` can be hand-edited and a coordinator that trusted it would accept an idle interval of zero — an idle printer polled as fast as it will go, which is the opposite of the feature. The floor of 5 also keeps an idle printer from being polled faster than a printing one.

## Considered Options

Rejected: a **significant-change filter at the entity layer** — only push an update when a value has moved more than a threshold — which is what #470 literally asks for and is the plausible-looking wrong answer here. No such machinery exists in the integration; `always_update` is `True` by default and `PrinterData` has no `__eq__`, so Home Assistant's own data comparison is an identity test that is always unequal and suppresses nothing today. More importantly, suppressing writes is precisely what makes a history graph lie: a temperature that was filtered out never appears on the graph, so a viewer reads a flat line where the printer was actually moving. Slowing the poll cuts the same number of rows without hiding anything — the samples that survive are still real samples at honest timestamps.

Rejected: **`always_update=False` plus value equality** on `PrinterData`. It looks like the free version of the above, but the CC2 print-status transition replay depends on listener notifications firing on every refresh; making refreshes with equal payloads silent would break that path, and the identity comparison would have to be replaced with a real one before it did anything at all.

Rejected: **a single global interval** for all printers. One number cannot suit both a resin printer warming up a build plate and an FDM printer mid-print, and the per-printer option costs nothing more to build once the field exists in the options flow — every transport's Options form already carries per-printer settings.

Rejected: **telling users to add a `recorder: exclude:` rule** for the Elegoo sensors. #470's reporter had already done exactly that, and it deletes the statistics they wanted along with the noise — it moves the problem into a graph nobody can read instead of reducing the work being done. The four round-trips per idle printer still happen.

## Consequences

- **Everything we learn by asking is now up to one idle interval late.** A started print, a finished print, a new thumbnail and a power-on are all detected *by a poll*, so at the 30-second default each of them surfaces up to 30 seconds after it happened, and at the 3600-second maximum up to an hour after. This is the cost of the feature and it is stated in the README rather than buried here; a user who cares about one of those latencies lowers the number for that printer.
- **The Canvas/AMS side-check keeps its own 30-second floor**, so once the idle interval reaches 30 seconds it runs on every poll rather than every *n*th. That is harmless — the poll it rides on became 15× rarer — and clamping the side-check to the poll interval instead would make filament colours stale by the idle interval on printers that do have a Canvas, which is a visible wrongness bought for no real saving.
- **The 30-second failed-poll cadence is deliberately untouched.** #171's "within a minute or so" recovery promise after a power-on, and the three tests that pin it, stay true: this decision changes what a *successful* idle poll costs, not how an unreachable printer is retried.
- **MQTT V1 printers keep their own traffic pattern.** The MQTT client tells the printer to auto-push status every 2 seconds on connect (`mqtt/client.py:280-283`), independently of this cadence, so a V1 printer's publish rate does not fall as fast as a WebSocket printer's request rate does. Slowing that push is a separate change with its own risk (the printer would then be the one deciding when to talk), and is not part of this decision.
