# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Transient routing to an already mounted view; never work or edit authority.

Own one instance per create_server, never a module-global registry. The caller
must inject the authenticated tenant and freshly authorize the project/artifact,
hash and revision through the normal store before reporting or queuing. An
opaque widget ID is correlation, not a conversation ID or human-click proof.
The UI acknowledges only after a validated exact-target refresh. No method here
generates artwork, grants editor access, changes working/final selection, or
proves delivery. Restart loses presence; the widget must reconnect.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
import math
import re
import threading
import time
import uuid


class LiveWorkspaceError(ValueError):
    def __init__(self, code, message, *, render_required=False):
        self.code = code
        self.message = message
        # Only absent/expired presence permits the caller's render fallback.
        self.render_required = render_required
        super().__init__(message)


def _ref(value):
    if type(value) is not str or re.fullmatch(r"[A-Za-z0-9_.:-]{1,200}", value) is None:
        raise LiveWorkspaceError("invalid_live_view", "Invalid bounded view identifier")
    return value


def _integer(value, minimum):
    if type(value) is not int or not minimum <= value <= 9007199254740991:
        raise LiveWorkspaceError("invalid_live_view", "Invalid bounded view version")
    return value


_TARGET_FIELDS = {"project_id", "selected_artifact_id", "artifact_sha256", "observed_project_revision"}


def _binding(value, *, navigation=True):
    fields = _TARGET_FIELDS | ({"navigation_generation"} if navigation else set())
    if type(value) is not dict or set(value) != fields:
        raise LiveWorkspaceError("invalid_live_view", "View binding fields differ")
    result = {"project_id": _ref(value["project_id"]),
              "observed_project_revision": _integer(value["observed_project_revision"], 1)}
    artifact, digest = value["selected_artifact_id"], value["artifact_sha256"]
    if artifact is None and digest is None and navigation:
        result.update(selected_artifact_id=None, artifact_sha256=None)
    else:
        result["selected_artifact_id"] = _ref(artifact)
        if type(digest) is not str or re.fullmatch(r"[a-f0-9]{64}", digest) is None:
            raise LiveWorkspaceError("invalid_live_view", "Invalid exact artwork hash")
        result["artifact_sha256"] = digest
    if navigation:
        result["navigation_generation"] = _integer(value["navigation_generation"], 0)
    return result


def _selection(binding):
    return tuple(binding[name] for name in ("project_id", "selected_artifact_id", "artifact_sha256"))


@dataclass
class _Receipt:
    command: dict
    deadline: float | None = None


@dataclass
class _View:
    binding: dict
    display_mode: str
    visible: bool
    deadline: float
    command: dict | None = None
    receipts: dict = field(default_factory=dict)


class LiveWorkspaceViews:
    """At most one pending command per live view, serialized under one lock.

    Up to 32 recent command receipts per view retain exact retries, including
    rejected or same-binding requests after a newer command. Terminal receipts
    expire after one lease interval; pending commands never expire separately
    from their view. Full receipt capacity refuses new commands until expiry.
    Source bindings include monotonically advancing navigation generations.
    Capacity never evicts live views. Only heartbeat report renews presence.
    """

    def __init__(self, *, lease_seconds=45, max_per_tenant=16, max_views=256, clock=time.monotonic):
        if (type(lease_seconds) not in (int, float) or not math.isfinite(lease_seconds)
                or not 1 <= lease_seconds <= 120
                or type(max_per_tenant) is not int or not 1 <= max_per_tenant <= 16
                or type(max_views) is not int or not 1 <= max_views <= 256):
            raise ValueError("Invalid bounded live-view configuration")
        self._lease_seconds = lease_seconds
        self._max_per_tenant = max_per_tenant
        self._max_views = max_views
        self._clock = clock
        self._lock = threading.Lock()
        self._views = {}

    def _now(self):
        now = self._clock()
        if type(now) not in (int, float) or not math.isfinite(now):
            raise ValueError("Invalid monotonic clock")
        return now

    def _prune(self, now):
        for key in [key for key, view in self._views.items() if view.deadline <= now]:
            del self._views[key]

    @staticmethod
    def _prune_receipts(view, now):
        for key in [key for key, receipt in view.receipts.items()
                    if receipt.deadline is not None and receipt.deadline <= now]:
            receipt = view.receipts.pop(key)
            if view.command is receipt.command:
                view.command = None

    def _terminal(self, view, command, now, **fields):
        command.update(fields)
        view.receipts[command["request_key"]].deadline = now + self._lease_seconds

    def _view(self, key, now):
        self._prune(now)
        view = self._views.get(key)
        if view is None:
            raise LiveWorkspaceError("live_view_unavailable", "View is absent or its presence lease expired",
                                     render_required=True)
        if not view.visible:
            raise LiveWorkspaceError("live_view_hidden", "View is not currently visible")
        self._prune_receipts(view, now)
        return view

    @staticmethod
    def _result(instance, command):
        return {"kind": "idemind.live-workspace-update", "widget_instance_id": instance,
                **deepcopy(command), "render_required": False}

    def report(self, tenant_id, widget_instance_id, *, binding, display_mode, visible):
        """Report a validated app snapshot, returning only a still-bound command.

        Every selection/project change must advance navigation_generation. A
        draft change should also advance it to prevent automatic draft loss.
        Hidden views retain bounded state but receive no command or route.
        """
        key = (_ref(tenant_id), _ref(widget_instance_id))
        binding = _binding(binding)
        if type(visible) is not bool or display_mode not in ("inline", "fullscreen", "pip"):
            raise LiveWorkspaceError("invalid_live_view", "Invalid view visibility or display mode")
        with self._lock:
            now = self._now()
            self._prune(now)
            view = self._views.get(key)
            if view is None:
                if (len(self._views) >= self._max_views or
                        sum(owner == key[0] for owner, _ in self._views) >= self._max_per_tenant):
                    raise LiveWorkspaceError("live_view_capacity", "Live-view capacity reached")
                view = _View(binding, display_mode, visible, now + self._lease_seconds)
                self._views[key] = view
            else:
                self._prune_receipts(view, now)
                old = view.binding
                generation = binding["navigation_generation"]
                if (generation < old["navigation_generation"] or
                        _selection(binding) != _selection(old) and generation <= old["navigation_generation"] or
                        binding["project_id"] == old["project_id"] and
                        binding["observed_project_revision"] < old["observed_project_revision"]):
                    raise LiveWorkspaceError("live_view_generation_conflict", "View report is stale")
                if view.command and view.command["state"] == "pending" and binding != old:
                    self._terminal(view, view.command, now, state="rejected", reason="view_changed")
                view.binding, view.display_mode, view.visible = binding, display_mode, visible
                view.deadline = now + self._lease_seconds
            command = view.command
            return {"kind": "idemind.live-workspace-view", "widget_instance_id": key[1],
                    "binding": deepcopy(view.binding), "display_mode": view.display_mode,
                    "visible": view.visible, "lease_seconds": self._lease_seconds,
                    "command": self._result(key[1], command) if visible and command and command["state"] == "pending" else None}

    def queue_update(self, tenant_id, widget_instance_id, *, expected_binding, target, request_key):
        """Route an independently authorized target, including another project.

        Revision numbers are comparable only within one project. The caller
        authorizes both source and target for the same authenticated tenant;
        the manager still requires the exact live source/navigation binding.
        """
        key = (_ref(tenant_id), _ref(widget_instance_id))
        expected_binding, target = _binding(expected_binding), _binding(target, navigation=False)
        request_key = _ref(request_key)
        if (target["project_id"] == expected_binding["project_id"] and
                target["observed_project_revision"] < expected_binding["observed_project_revision"]):
            raise LiveWorkspaceError("live_view_generation_conflict", "Target project revision is stale")
        with self._lock:
            view = self._view(key, self._now())
            command = view.command
            receipt = view.receipts.get(request_key)
            if receipt:
                if receipt.command["source_binding"] != expected_binding or receipt.command["target"] != target:
                    raise LiveWorkspaceError("live_view_request_conflict", "Request key was used with different view data")
                return self._result(key[1], receipt.command)
            if view.binding != expected_binding:
                raise LiveWorkspaceError("live_view_generation_conflict", "Expected view binding is no longer current")
            if command and command["state"] == "pending":
                raise LiveWorkspaceError("live_view_pending", "Reconcile the existing pending view update first")
            if len(view.receipts) >= 32:
                raise LiveWorkspaceError("live_view_receipt_capacity", "Recent view-request receipts are full; reconcile or wait")
            view.command = {"command_id": uuid.uuid4().hex, "request_key": request_key, "state": "pending",
                            "source_binding": expected_binding, "target": target}
            view.receipts[request_key] = _Receipt(view.command)
            return self._result(key[1], view.command)

    def read_update(self, tenant_id, widget_instance_id, *, command_id, request_key,
                    expected_binding, target):
        """Read one exact receipt without reporting presence or issuing a command.

        Source and target authorization belongs to the caller, as for queue_update.
        This observation never renews a lease, acknowledges display or chooses work.
        """
        key = (_ref(tenant_id), _ref(widget_instance_id))
        command_id, request_key = _ref(command_id), _ref(request_key)
        expected_binding, target = _binding(expected_binding), _binding(target, navigation=False)
        with self._lock:
            view = self._view(key, self._now())
            receipt = view.receipts.get(request_key)
            if (receipt is None or receipt.command["command_id"] != command_id or
                    receipt.command["source_binding"] != expected_binding or
                    receipt.command["target"] != target):
                raise LiveWorkspaceError("live_view_request_conflict", "The exact update receipt is unavailable")
            return self._result(key[1], receipt.command)

    def ack(self, tenant_id, widget_instance_id, *, command_id, navigation_generation, accepted,
            applied_binding=None):
        """Record app-reported refresh outcome, never independently verified delivery.

        ACK does not renew the lease. Refresh acceptance requires exact target
        identity and revision, plus a newer generation for a changed selection.
        """
        key = (_ref(tenant_id), _ref(widget_instance_id))
        command_id, navigation_generation = _ref(command_id), _integer(navigation_generation, 0)
        if type(accepted) is not bool or accepted and applied_binding is None or not accepted and applied_binding is not None:
            raise LiveWorkspaceError("invalid_live_view", "Acknowledgement fields differ")
        applied_binding = _binding(applied_binding) if accepted else None
        with self._lock:
            now = self._now()
            view = self._view(key, now)
            command = next((receipt.command for receipt in view.receipts.values()
                            if receipt.command["command_id"] == command_id), None)
            if command is None:
                raise LiveWorkspaceError("live_view_command_conflict", "Acknowledgement does not match this view command")
            if navigation_generation != command["source_binding"]["navigation_generation"]:
                raise LiveWorkspaceError("live_view_generation_conflict", "Acknowledgement navigation differs")
            if command["state"] != "pending":
                if (command["state"] == "applied" and accepted and command.get("applied_binding") == applied_binding or
                        command["state"] == "rejected" and not accepted):
                    return self._result(key[1], command)
                raise LiveWorkspaceError("live_view_command_conflict", "Command already has a different terminal outcome")
            if view.binding != command["source_binding"]:
                raise LiveWorkspaceError("live_view_generation_conflict", "View changed before acknowledgement")
            if accepted:
                wanted = command["target"]
                generation = applied_binding["navigation_generation"]
                if ({name: applied_binding[name] for name in _TARGET_FIELDS} != wanted or
                        generation < navigation_generation or
                        _selection(applied_binding) != _selection(command["source_binding"]) and generation <= navigation_generation):
                    raise LiveWorkspaceError("live_view_scope_conflict", "Refreshed view does not match the exact target")
                view.binding = applied_binding
                self._terminal(view, command, now, state="applied", applied_binding=applied_binding)
            else:
                self._terminal(view, command, now, state="rejected", reason="app_rejected")
            return self._result(key[1], command)
