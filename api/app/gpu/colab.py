"""Colab v1beta runtime lifecycle + v1 long-running Operations (official discoveries)."""

from __future__ import annotations

import json
import re
import time
import uuid

import httpx

from app.security import decrypt_secret, encrypt_secret

from .google import GoogleError, GoogleService


class ColabError(GoogleError):
    pass


class ColabAllocationError(ColabError):
    def __init__(self, code, reason):
        self.reason = reason
        # Only the numeric code is shown; Google's own text may carry private data.
        if reason == "NO_RUNTIMES":
            message = "Colab 暂时无法分配运行时（NO_RUNTIMES）；请稍后重试"
        elif reason in {"QUOTA_DENIED", "QUOTA_DENIED_REQUESTED_VARIANTS", "GCE_QUOTA_EXCEEDED"}:
            message = f"Colab 当前机型暂无可用配额（{reason}）；请稍后重试或切换机型"
        elif reason == "QUOTA_EXCEEDED_USAGE_TIME":
            message = "当前 Google 账号已达到 Colab 使用时长上限（QUOTA_EXCEEDED_USAGE_TIME），请等待恢复或切换账号"
        elif reason == "DENYLISTED":
            message = "当前 Google 账号被 Colab 临时限制（DENYLISTED），请暂停重试或更换账号"
        elif reason in {"CAPACITY_UNAVAILABLE", "ACCELERATOR_UNAVAILABLE"}:
            message = f"Colab 无法分配当前运行时（HTTP {code}）"
        else:
            message = f"Colab 分配 Operation 失败（code {code}）"
        super().__init__(message)


_CLI_PUBLIC_CLIENT_ID = "764086051850-6qr4p6gpi6hn506pt8ejuq83di341hur.apps.googleusercontent.com"
_TUNNEL_BASE_URL = "https://colab.research.google.com"
_XSSI_PREFIX = ")]}'\n"
# Accelerators that only exist in high-memory form on Colab (never send shape=hm).
_HIGH_MEM_ONLY_ACCELERATORS = frozenset({"L4", "G4", "H100", "V5E1", "V6E1"})
_TUNNEL_OUTCOME_ERRORS: dict[object, tuple[int, str]] = {
    1: (412, "QUOTA_DENIED"),
    "QUOTA_DENIED": (412, "QUOTA_DENIED"),
    "QUOTA_DENIED_REQUESTED_VARIANTS": (412, "QUOTA_DENIED_REQUESTED_VARIANTS"),
    2: (429, "QUOTA_EXCEEDED_USAGE_TIME"),
    "QUOTA_EXCEEDED_USAGE_TIME": (429, "QUOTA_EXCEEDED_USAGE_TIME"),
    3: (503, "GCE_QUOTA_EXCEEDED"),
    "GCE_QUOTA_EXCEEDED": (503, "GCE_QUOTA_EXCEEDED"),
    5: (403, "DENYLISTED"),
    "DENYLISTED": (403, "DENYLISTED"),
    "NO_RUNTIMES": (503, "NO_RUNTIMES"),
    "CAPACITY_UNAVAILABLE": (503, "CAPACITY_UNAVAILABLE"),
    "ACCELERATOR_UNAVAILABLE": (400, "ACCELERATOR_UNAVAILABLE"),
}


def _uuid_to_web_safe_base64(uuid_val: uuid.UUID) -> str:
    uuid_str = str(uuid_val)
    return uuid_str.replace("-", "_") + ("." * (44 - len(uuid_str)))


_RUNTIME_ID = re.compile(r"^[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_RUNTIME = re.compile(r"^runtimes/([a-z](?:[a-z0-9-]{0,61}[a-z0-9])?)$")
_OPERATION = re.compile(r"^operations/[A-Za-z0-9._~-]+$")
_VARIANTS = {"VARIANT_CPU", "VARIANT_GPU", "VARIANT_TPU"}
_VARIANT_ALIASES = {"CPU": "VARIANT_CPU", "GPU": "VARIANT_GPU", "TPU": "VARIANT_TPU"}
_SHAPES = {"SHAPE_STANDARD", "SHAPE_HIGHMEM"}
_SHAPE_ALIASES = {"STANDARD": "SHAPE_STANDARD", "HIGHMEM": "SHAPE_HIGHMEM"}


class _GoogleAdapter:
    """Share one HTTP client with OAuth and leave injected clients to their caller."""

    def __init__(self, client, timeout, google, credential_owner):
        self._client = client
        self._owns_client = client is None
        self.timeout = timeout
        self._google = google
        self._owns_google = google is None
        self._credential_owner = credential_owner

    @property
    def client(self):
        if self._client is None:
            self._client = httpx.Client(timeout=httpx.Timeout(self.timeout), follow_redirects=False)
        return self._client

    @property
    def google(self):
        if self._google is None:
            self._google = GoogleService(
                self.store, self._credential_owner, account_id=self.account_id, client=self.client,
            )
        return self._google

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        if getattr(self, "_owns_client", False) and self._client is not None:
            self._client.close()
            self._client = None
        if getattr(self, "_owns_google", False):
            self._google = None


class GoogleColabProvider(_GoogleAdapter):
    is_mock = False

    def __init__(
        self,
        store,
        owner_id,
        *,
        account_id=None,
        lease_id=None,
        client=None,
        google=None,
        base_url="https://colaboratory.googleapis.com",
        timeout=10.0,
    ):
        self.store, self.owner_id, self.account_id = store, owner_id, account_id
        cred_owner = None
        if google is None:
            from app.users import credential_owner_for_account

            cred_owner = credential_owner_for_account(store, owner_id, account_id, lease_id=lease_id)
        super().__init__(client, timeout, google, cred_owner)
        self.base_url = base_url.rstrip("/")

    def _request(self, method, path, *, params=None, json=None, before_submit=None):
        token = self.google.access_token("colab")
        if before_submit:
            before_submit()
        try:
            response = self.client.request(
                method,
                self.base_url + path,
                params=params,
                json=json,
                headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise ColabError("Colab API 网络异常，远端结果可能未知，将保留租约进行协调") from exc
        if response.status_code >= 400 and response.status_code != 404:
            raise ColabError(f"Colab API 请求失败（HTTP {response.status_code}）")
        return response

    @staticmethod
    def _json(response):
        try:
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError()
            return payload
        except ValueError as exc:
            raise ColabError("Colab API 返回无效 JSON") from exc

    def _is_cli_tunnel(self, lease: dict | None = None) -> bool:
        if isinstance(lease, dict):
            # A credential refresh must not change the protocol of an existing
            # allocation. Older leases already persisted the nbh or REST name.
            tunnel = bool(lease.get("tunnel_endpoint") or lease.get("tunnel_nbh"))
            protocol = lease.get("allocation_protocol")
            if protocol is not None:
                if (protocol not in {"rest", "tunnel"} or (protocol == "rest" and tunnel)
                        or (protocol == "tunnel" and lease.get("operation_name")
                            and lease["operation_name"] != "operations/tunnel-" + lease["runtime_id"])):
                    raise ColabError("租约协议不一致")
                return protocol == "tunnel"
            if tunnel:
                return True
            if lease.get("shared_keepalive") and (
                lease.get("operation_name") or lease.get("handle") or lease.get("runtime_observed")
            ):
                return False
        try:
            cred = self.google._credential("colab", account_id=self.account_id)
        except Exception:
            cred = None
        if isinstance(cred, dict):
            cid = str(cred.get("client_id") or "").strip()
            if cid == _CLI_PUBLIC_CLIENT_ID or cid.startswith("764086051850-"):
                return True
        return False

    def _tunnel_request(self, method: str, path: str, *, params: dict | None = None, headers: dict | None = None,
                        shared=False, before_submit=None):
        token = self.google.access_token("colab")
        req_params = {"authuser": "0"}
        if params:
            req_params.update(params)
        req_headers = {
            "Authorization": "Bearer " + token,
            "Accept": "application/json",
            "X-Colab-Client-Agent": "colab-cli",
        }
        if headers:
            req_headers.update(headers)
        if before_submit:
            before_submit()
        try:
            response = self.client.request(
                method,
                _TUNNEL_BASE_URL + path,
                params=req_params,
                headers=req_headers,
            )
        except httpx.HTTPError as exc:
            raise ColabError("Colab 隧道网络异常，远端结果可能未知，将保留租约进行协调") from exc
        if path == "/tun/m/assign" and response.status_code >= 400:
            try:
                body = self._tunnel_json(response)
            except (ColabError, TypeError):
                body = {}
            if shared and (body.get("endpoint") or body.get("runtimeProxyInfo")
                           or body.get("nbh") not in (None, (params or {}).get("nbh"))):
                raise ColabError("隧道返回了冲突的分配信息")
            outcome = self._tunnel_outcome_error(body)
            if outcome:
                raise ColabAllocationError(*outcome)
            if shared:
                # A status alone is not proof of a capacity rejection. On a
                # failed POST the assignment may exist, so reconcile by nbh.
                if method == "GET":
                    raise ColabAllocationError(response.status_code, "allocation_failed")
                raise ColabError("Colab 隧道分配结果未确认")
            if response.status_code == 412:
                raise ColabAllocationError(412, "CAPACITY_UNAVAILABLE")
            if response.status_code == 503 and method.upper() == "GET":
                raise ColabAllocationError(503, "CAPACITY_UNAVAILABLE")
            if response.status_code == 400 and (params or {}).get("accelerator"):
                raise ColabAllocationError(400, "ACCELERATOR_UNAVAILABLE")
        if response.status_code >= 400 and response.status_code != 404:
            raise ColabError(f"Colab 隧道请求失败（HTTP {response.status_code}）")
        return response

    @staticmethod
    def _tunnel_json(response) -> dict:
        text = response.text or ""
        if text.startswith(_XSSI_PREFIX):
            text = text[len(_XSSI_PREFIX) :]
        if not text.strip():
            return {}
        try:
            payload = json.loads(text)
            if not isinstance(payload, dict):
                raise ValueError()
            return payload
        except ValueError as exc:
            raise ColabError("Colab 隧道返回无效 JSON") from exc

    def _tunnel_assignments(self, *, require_confirmation=False) -> list[dict]:
        payload = self._tunnel_json(self._tunnel_request("GET", "/tun/m/assignments"))
        rows = payload.get("assignments")
        if require_confirmation and (
            not isinstance(rows, list) or any(not isinstance(row, dict) or not row.get("endpoint") for row in rows)
        ):
            raise ColabError("Colab 隧道列表未确认")
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    def list_specs(self):
        if self._is_cli_tunnel():
            info = self._tunnel_json(self._tunnel_request("GET", "/tun/m/ccu-info"))
            specs = [
                {
                    "key": {"variant": "VARIANT_CPU", "accelerator": "NONE", "shape": "SHAPE_STANDARD"},
                    "eligible": True,
                }
            ]
            for gpu in info.get("eligibleGpus") or []:
                if isinstance(gpu, str) and gpu:
                    specs.append(
                        {
                            "key": {"variant": "VARIANT_GPU", "accelerator": gpu.upper(), "shape": "SHAPE_STANDARD"},
                            "eligible": True,
                        }
                    )
                    if gpu.upper() not in _HIGH_MEM_ONLY_ACCELERATORS:
                        specs.append(
                            {
                                "key": {"variant": "VARIANT_GPU", "accelerator": gpu.upper(), "shape": "SHAPE_HIGHMEM"},
                                "eligible": True,
                            }
                        )
            for tpu in info.get("eligibleTpus") or []:
                if isinstance(tpu, str) and tpu:
                    specs.append(
                        {
                            "key": {"variant": "VARIANT_TPU", "accelerator": tpu.upper(), "shape": "SHAPE_STANDARD"},
                            "eligible": True,
                        }
                    )
            return specs
        return self._json(self._request("GET", "/v1beta/runtimespecs")).get("runtimeSpecs", [])

    def subscription(self):
        if self._is_cli_tunnel():
            info = self._tunnel_json(self._tunnel_request("GET", "/tun/m/ccu-info"))
            from .ccu import normalize_subscription

            sample = normalize_subscription(info)
            return {
                "name": "subscription",
                "tier": "SUBSCRIPTION_TIER_PRO" if (sample["balance"] or 0) > 0 else "SUBSCRIPTION_TIER_NONE",
                "paidComputeUnitsBalance": sample["balance"],
                "consumptionRateHourly": sample["rate"],
                "assignmentsCount": sample["assignments"],
                "eligibleGpus": info.get("eligibleGpus", []),
            }
        return self._json(self._request("GET", "/v1beta/subscription"))

    def list_runtimes(self):
        if self._is_cli_tunnel():
            out = []
            for a in self._tunnel_assignments():
                endpoint = a.get("endpoint")
                if not endpoint:
                    continue
                variant_num = a.get("variant")
                variant = "VARIANT_GPU" if variant_num in (1, "GPU", "VARIANT_GPU") else ("VARIANT_TPU" if variant_num in (2, "TPU", "VARIANT_TPU") else "VARIANT_CPU")
                shape_num = a.get("machineShape")
                shape = "SHAPE_HIGHMEM" if shape_num in (1, "HIGH_RAM", "SHAPE_HIGHMEM") else "SHAPE_STANDARD"
                out.append(
                    {
                        "name": f"runtimes/{endpoint}",
                        "runtimeSpec": {
                            "variant": variant,
                            "accelerator": str(a.get("accelerator") or "NONE"),
                            "shape": shape,
                        },
                        "version": "colab-cli-tunnel",
                    }
                )
            return out
        # Never return Google's raw connectionInfo to routes.
        rows = self._json(self._request("GET", "/v1beta/runtimes")).get("runtimes", [])
        return [
            {"name": r.get("name"), "runtimeSpec": r.get("runtimeSpec"), "version": r.get("version")}
            for r in rows
        ]

    def _lease(self, runtime_id, request_id=None, job_id=None):
        for lease in self.store.list("leases", self.owner_id):
            if (
                lease.get("runtime_id") != runtime_id
                or not lease.get("owner_job_id")
                or not lease.get("request_id")
            ):
                continue
            if request_id and request_id != lease.get("request_id"):
                continue
            if job_id and job_id != lease.get("owner_job_id"):
                continue
            if lease.get("provider", "colab") != "colab":
                continue
            if lease.get("shared_keepalive") and (
                lease.get("account_id") != self.account_id or lease.get("state") == "deleted"
            ):
                continue
            return lease
        raise ColabError("拒绝操作未登记归属的 runtime；不会触碰用户手动运行时")

    def _owned(self, handle):
        if not isinstance(handle, dict) or handle.get("owner_id") != self.owner_id:
            raise ColabError("Colab 租约归属无效")
        runtime = handle.get("runtime_name", "")
        match = _RUNTIME.fullmatch(runtime)
        if not match or handle.get("runtime_id") != match.group(1):
            raise ColabError("Colab runtime 句柄无效")
        return self._lease(
            match.group(1), handle.get("request_id"), handle.get("owner_job_id") or handle.get("job_id")
        )

    @staticmethod
    def _spec(spec):
        if not isinstance(spec, dict):
            raise ColabError("runtimeSpec 必须来自当前账户真实可用规格的 key")
        if "key" in spec:
            if spec.get("eligible") is not True:
                raise ColabError("runtimeSpec 必须明确标记 eligible=true")
            key = spec["key"]
        else:
            key = spec
        if not isinstance(key, dict):
            raise ColabError("runtimeSpec 必须来自当前账户真实可用规格的 key")
        key = dict(key)
        key["variant"] = _VARIANT_ALIASES.get(key.get("variant"), key.get("variant"))
        key["shape"] = _SHAPE_ALIASES.get(key.get("shape"), key.get("shape"))
        if (
            set(key) != {"variant", "accelerator", "shape"}
            or key.get("variant") not in _VARIANTS
            or key.get("shape") not in _SHAPES
        ):
            raise ColabError("runtimeSpec 必须来自当前账户真实可用规格的 key")
        if not isinstance(key.get("accelerator"), str) or not key["accelerator"]:
            raise ColabError("runtimeSpec accelerator 无效")
        return dict(key)

    @staticmethod
    def _operation_failure(operation):
        """Summarise a failed allocation Operation by its code and ErrorInfo reason only.

        Google's message and metadata may contain credentials or notebook data.
        """
        error = operation.get("error")
        if not error:
            return {}
        reason = next((d.get("reason") for d in error.get("details") or []
                       if d.get("@type") == "type.googleapis.com/google.rpc.ErrorInfo"), None)
        return {"allocation_failed": True,
                "allocation_error_code": error.get("code", "unknown"),
                "allocation_failure_reason": reason}

    @staticmethod
    def _raise_operation_error(operation):
        failure = GoogleColabProvider._operation_failure(operation)
        if failure:
            raise ColabAllocationError(failure["allocation_error_code"], failure["allocation_failure_reason"])

    @staticmethod
    def _tunnel_outcome_error(payload: dict) -> tuple[int, str] | None:
        outcome = payload.get("outcome")
        key = outcome.strip().upper() if isinstance(outcome, str) else outcome
        return _TUNNEL_OUTCOME_ERRORS.get(key) if type(key) in (int, str) else None

    @staticmethod
    def _tunnel_success(payload):
        outcome = payload.get("outcome")
        return ("outcome" not in payload or type(outcome) is int and outcome == 4
                or outcome in ("SUCCESS", "OUTCOME_SUCCESS"))

    @staticmethod
    def _tunnel_params(nbh: str, key: dict) -> dict:
        params: dict[str, str] = {"nbh": nbh}
        variant = key.get("variant")
        accelerator = str(key.get("accelerator") or "NONE").upper()
        shape = key.get("shape")
        if variant == "VARIANT_GPU":
            params["variant"] = "GPU"
            if accelerator and accelerator != "NONE":
                params["accelerator"] = accelerator
        elif variant == "VARIANT_TPU":
            params["variant"] = "TPU"
            if accelerator and accelerator != "NONE":
                params["accelerator"] = accelerator
        if shape == "SHAPE_HIGHMEM" and accelerator not in _HIGH_MEM_ONLY_ACCELERATORS:
            params["shape"] = "hm"
        return params

    def _create_tunnel(self, lease: dict, key: dict, request_uuid: uuid.UUID, request_id: str,
                       runtime_id: str, before_submit=None) -> dict:
        nbh = _uuid_to_web_safe_base64(request_uuid)
        params = self._tunnel_params(nbh, key)
        self.store.update("leases", lease["id"], {
            "tunnel_nbh": nbh, "requested_spec": key, "operation_done": False,
        }, self.owner_id)
        try:
            shared = lease.get("shared_keepalive") is True
            first = self._tunnel_json(self._tunnel_request("GET", "/tun/m/assign", params=params, shared=shared))
            if shared and first.get("nbh") not in (None, nbh):
                raise ColabError("隧道请求标识不匹配")
            if shared and (first.get("endpoint") or first.get("runtimeProxyInfo")):
                # Even a read may discover an existing binding. Never treat
                # contradictory or foreign assignment data as proof of absence.
                self.store.update("leases", lease["id"], {"unsubmitted_request_id": None}, self.owner_id)
                if not self._tunnel_success(first) or not first.get("endpoint") or not first.get("runtimeProxyInfo"):
                    raise ColabError("隧道绑定待核实")
            first_err = self._tunnel_outcome_error(first)
            if first_err is not None:
                raise ColabAllocationError(*first_err)
            if shared and not self._tunnel_success(first):
                raise ColabAllocationError(400, "allocation_failed")
            if "endpoint" in first and isinstance(first.get("runtimeProxyInfo"), dict):
                assigned = first
            else:
                xsrf = first.get("token")
                if not isinstance(xsrf, str) or not xsrf:
                    raise ColabError("Colab 隧道分配未返回 XSRF 令牌")
                assigned = self._tunnel_json(
                    self._tunnel_request(
                        "POST",
                        "/tun/m/assign",
                        params=params,
                        headers={"X-Goog-Colab-Token": xsrf},
                        before_submit=before_submit, shared=shared,
                    )
                )
            assigned_err = self._tunnel_outcome_error(assigned)
            if shared and (
                assigned.get("nbh") not in (None, nbh) or not self._tunnel_success(assigned) and (
                    not assigned_err or assigned.get("endpoint") or assigned.get("runtimeProxyInfo")
                )
            ):
                raise ColabError("Colab 隧道分配结果未确认")
            if assigned_err is not None:
                raise ColabAllocationError(*assigned_err)
        except ColabAllocationError:
            if int(lease.get("create_attempts") or 0) <= 1:
                self.store.update("leases", lease["id"], {
                    "operation_done": True, "submit_pending": False, "confirmed_absent": True,
                    "tunnel_rejected": True, "unsubmitted_request_id": None,
                }, self.owner_id)
            raise
        op_name = self._save_tunnel(lease, key, nbh, assigned)["operation_name"]
        return {
            "runtime_name": "runtimes/" + runtime_id,
            "operation_name": op_name,
            "ready": True,
            "runtime_id": runtime_id,
            "request_id": request_id,
            "owner_id": self.owner_id,
        }

    def _bind_tunnel(self, lease, endpoint, patch):
        if not lease.get("shared_keepalive") and not hasattr(self.store, "bind_tunnel"):
            return self.store.update("leases", lease["id"], patch, self.owner_id)
        current = self.store.bind_tunnel(lease, endpoint, patch)
        if not current:
            raise ColabError("隧道归属有冲突，保留租约待核实")
        return current

    def _save_tunnel(self, lease: dict, key: dict, nbh: str, assigned: dict) -> dict:
        endpoint = assigned.get("endpoint")
        if lease.get("shared_keepalive") and assigned.get("nbh") not in (None, nbh):
            raise ColabError("隧道响应与当前租约不匹配")
        proxy = assigned.get("runtimeProxyInfo") or {}
        proxy_url = proxy.get("url")
        proxy_token = proxy.get("token")
        if not (isinstance(endpoint, str) and endpoint and isinstance(proxy_url, str) and proxy_url and isinstance(proxy_token, str) and proxy_token):
            raise ColabError("Colab 隧道分配响应缺少 endpoint 或代理连接信息")
        ttl = int(proxy.get("tokenExpiresInSeconds") or 3600)
        op_name = f"operations/tunnel-{lease['runtime_id']}"
        return self._bind_tunnel(
            lease, endpoint,
            {
                "operation_name": op_name,
                "operation_done": True,
                "submit_pending": False,
                "runtime_observed": True,
                "requested_spec": key,
                "tunnel_endpoint": endpoint,
                "tunnel_nbh": nbh,
                "proxy_url": proxy_url.rstrip("/"),
                "encrypted_proxy_token": encrypt_secret(proxy_token),
                "proxy_token_expires_at": time.time() + max(60, ttl - 60),
            },
        )

    @staticmethod
    def _tunnel_absent(lease):
        if not lease.get("shared_keepalive"):
            return bool(lease.get("operation_done") or not int(lease.get("create_attempts") or 0))
        # Legacy reconciliation wrote operation_done on a token-only read
        # even when the original POST was still in flight.
        return bool(lease.get("tunnel_rejected") and lease.get("confirmed_absent")
                    and lease.get("submit_pending") is False and not lease.get("runtime_observed")
                    and not lease.get("tunnel_endpoint"))

    def _reconcile_tunnel_by_nbh(self, lease: dict) -> dict:
        """Read only our deterministic assignment. Ambiguous responses retain the lease."""
        if self._tunnel_absent(lease) or not int(lease.get("create_attempts") or 0):
            return lease
        try:
            request_uuid = uuid.UUID(lease["request_id"])
            nbh = _uuid_to_web_safe_base64(request_uuid)
            if request_uuid.version != 4 or lease.get("tunnel_nbh") not in (None, nbh):
                return lease
            key = self._spec(lease.get("requested_spec") or lease.get("selected_spec"))
            response = self._tunnel_request("GET", "/tun/m/assign", params=self._tunnel_params(nbh, key),
                                            shared=lease.get("shared_keepalive") is True)
            if response.status_code != 200:
                return lease
            payload = self._tunnel_json(response)
            if not self._tunnel_success(payload):
                return lease
            if payload.get("endpoint") and isinstance(payload.get("runtimeProxyInfo"), dict):
                return self._save_tunnel(lease, key, nbh, payload)
            if set(payload) == {"token"} and isinstance(payload["token"], str) and payload["token"].strip():
                if lease.get("submit_pending") or lease.get("shared_keepalive"):
                    # This read can race the original POST, even after its
                    # scheduler claim expired. Old shared leases have no
                    # submission marker at all. Only the scheduler can prove
                    # that an intent never reached the wire.
                    return lease
                return self.store.update("leases", lease["id"], {
                    "operation_done": True, "confirmed_absent": True,
                }, self.owner_id)
        except (ColabError, ValueError, TypeError, AttributeError):
            pass
        return lease

    def create(self, spec, request_id, job_id, runtime_id, *, before_submit=None):
        if not isinstance(runtime_id, str) or not _RUNTIME_ID.fullmatch(runtime_id):
            raise ColabError("runtimeId 必须是字母开头的 RFC1034 标识")
        try:
            request_uuid = uuid.UUID(request_id)
        except (TypeError, ValueError, AttributeError) as exc:
            raise ColabError("Colab requestId 必须是 UUID4") from exc
        if request_uuid.version != 4:
            raise ColabError("Colab requestId 必须是 UUID4")
        lease = self._lease(runtime_id, request_id, job_id)
        key = self._spec(spec)
        tunnel = self._is_cli_tunnel(lease)
        if lease.get("shared_keepalive"):
            self.store.update("leases", lease["id"], {
                "allocation_protocol": "tunnel" if tunnel else "rest",
            }, self.owner_id)
        if tunnel:
            return self._create_tunnel(lease, key, request_uuid, request_id, runtime_id, before_submit)
        response = self._request(
            "POST",
            "/v1beta/runtimes",
            params={"requestId": request_id, "runtimeId": runtime_id},
            json={"runtimeSpec": key},
            before_submit=before_submit,
        )
        operation = self._json(response)
        name = operation.get("name")
        if not isinstance(name, str) or not _OPERATION.fullmatch(name):
            raise ColabError("创建响应缺少合法 Operation，保留既定 runtimeId 待协调")
        lease = self.store.update(
            "leases",
            lease["id"],
            {"operation_name": name, "operation_done": operation.get("done") is True,
             "requested_spec": key, "submit_pending": False},
            self.owner_id,
        )
        if lease.get("shared_keepalive"):
            self._remember_operation(lease, operation)
        self._raise_operation_error(operation)
        return {
            "runtime_name": "runtimes/" + runtime_id,
            "operation_name": name,
            "ready": operation.get("done") is True,
            "runtime_id": runtime_id,
            "request_id": request_id,
            "owner_id": self.owner_id,
        }

    def _operation(self, handle, lease):
        name = handle.get("operation_name") or lease.get("operation_name")
        if not name:
            return None
        if lease.get("shared_keepalive") and name != lease.get("operation_name"):
            raise ColabError("运行时操作已变更")
        if not _OPERATION.fullmatch(name):
            raise ColabError("Operation 名称无效")
        response = self._request("GET", "/v1/" + name)
        if response.status_code == 404:
            # Missing operation is not proof of runtime deletion; inspect runtime below.
            return None
        return self._json(response)

    def _read_shared_assignment(self, lease):
        key = self._spec(lease.get("requested_spec") or lease["selected_spec"])
        params = self._tunnel_params(lease["tunnel_nbh"], key)
        response = self._tunnel_request("GET", "/tun/m/assign", params=params, shared=True)
        body = self._tunnel_json(response)
        if (response.status_code != 200 or not self._tunnel_success(body)
                or body.get("nbh") not in (None, lease["tunnel_nbh"])):
            raise ColabError("隧道归属待确认")
        return body

    def _empty_assignment(self, lease, body):
        # XSRF replies can echo the requested variant and accelerator. These
        # fields must agree with our nbh/spec and must not describe an endpoint.
        key = self._spec(lease.get("requested_spec") or lease["selected_spec"])
        params = self._tunnel_params(lease["tunnel_nbh"], key)
        expected = dict(params, acc=params.get("accelerator"))
        return bool(
            lease.get("tunnel_listed") and isinstance(body.get("token"), str) and body["token"].strip()
            and all(k in expected and v == expected[k] for k, v in body.items() if k != "token")
        )

    def _matching_tunnel(self, lease):
        endpoint = lease.get("tunnel_endpoint")
        assignments = self._tunnel_assignments(require_confirmation=bool(lease.get("shared_keepalive")))
        matches = [a for a in assignments if endpoint and a.get("endpoint") == endpoint]
        if lease.get("shared_keepalive"):
            nbh = lease.get("tunnel_nbh")
            if (not nbh or nbh != _uuid_to_web_safe_base64(uuid.UUID(lease["request_id"]))
                    or len(matches) > 1 or any(a.get("nbh") not in (None, nbh) for a in matches)
                    or any(a.get("nbh") == nbh and a.get("endpoint") != endpoint for a in assignments)):
                raise ColabError("隧道已更换归属")
            if not matches:
                # A newly assigned endpoint can be absent from the list.
                # Require an independent negative read of the original nbh.
                body = self._read_shared_assignment(lease)
                if not self._empty_assignment(lease, body):
                    raise ColabError("隧道释放结果待确认")
            elif not matches[0].get("nbh"):
                # Endpoints and proxy URLs can be reused. Never adopt credentials
                # from an unbound list entry, even if only its token changed.
                body = self._read_shared_assignment(lease)
                if body.get("endpoint") != endpoint:
                    raise ColabError("隧道绑定已变更")
                return body
        return matches[0] if matches else None

    def _sync_tunnel_lease(self, lease: dict, *, require_proxy=False) -> dict | None:
        matched = self._matching_tunnel(lease)
        if matched is None:
            return None
        proxy = matched.get("runtimeProxyInfo") or {}
        patch: dict = {}
        if lease.get("shared_keepalive"):
            if not all(isinstance(proxy.get(k), str) and proxy[k].strip() for k in ("url", "token")):
                if require_proxy:
                    raise ColabError("隧道代理凭据待确认")
                proxy = {}  # Never merge a partial refresh with cached credentials.
            if not lease.get("tunnel_listed"):
                patch["tunnel_listed"] = True
        if isinstance(proxy.get("url"), str) and proxy["url"]:
            patch["proxy_url"] = proxy["url"].rstrip("/")
        if isinstance(proxy.get("token"), str) and proxy["token"]:
            patch["encrypted_proxy_token"] = encrypt_secret(proxy["token"])
            ttl = int(proxy.get("tokenExpiresInSeconds") or 3600)
            patch["proxy_token_expires_at"] = time.time() + max(60, ttl - 60)
        if patch or lease.get("shared_keepalive"):
            self._bind_tunnel(lease, lease["tunnel_endpoint"], patch)
        return matched

    def _remember_operation(self, lease, operation):
        failure = self._operation_failure(operation) if operation else {}
        if not lease.get("shared_keepalive") or not operation or operation.get("done") is not True:
            return failure
        runtime = "runtimes/" + lease["runtime_id"]
        if (operation.get("name") != lease.get("operation_name")
                or (operation.get("metadata") or {}).get("runtime") not in (None, runtime)
                or (operation.get("response") or {}).get("name") not in (None, runtime)
                or failure and (operation.get("response") or lease.get("rest_created"))
                or not failure and lease.get("allocation_error")):
            raise ColabError("运行时操作与申请不一致")
        if failure:
            from .instances import ALLOCATION_REASONS

            reason = failure.get("allocation_failure_reason")
            if not isinstance(reason, str) or reason not in ALLOCATION_REASONS:
                reason = "allocation_failed"
            # The next runtime GET can fail independently of a terminal
            # Operation. Persist only a known code, never its message/details.
            patch = {"allocation_error": reason}
        else:
            patch = {"rest_created": True}
            if (operation.get("response") or {}).get("name") == runtime:
                patch["rest_created_name"] = runtime
        if not all(lease.get(k) == v for k, v in patch.items()):
            self.store.update("leases", lease["id"], patch, self.owner_id)
            lease.update(patch)
        return failure

    def _rest_absent(self, lease, runtime_name):
        """Corroborate a shared runtime GET 404 for both inspect and delete."""
        if lease.get("rest_delete_ack"):
            return True
        rejected = bool(lease.get("allocation_error") and not lease.get("rest_created"))
        if not lease.get("runtime_observed") and not rejected:
            # A successful or unresolved create can still be absent from both
            # reads before it becomes visible. Keep its original handle.
            return False
        # A partial page is not negative evidence. Bound I/O even if the
        # provider loops or the account has an unusually long listing.
        pages = set()
        params = None
        for _ in range(5):
            response = self._request("GET", "/v1beta/runtimes", params=params)
            if response.status_code != 200:
                return False
            body = self._json(response)
            rows = body.get("runtimes")
            if not isinstance(rows, list) or body.get("error") or body.get("unreachable"):
                return False
            for row in rows:
                name = row.get("name") if isinstance(row, dict) else None
                if not isinstance(name, str) or not _RUNTIME.fullmatch(name):
                    return False
                if name == runtime_name:
                    if not lease.get("runtime_observed"):
                        self.store.update("leases", lease["id"], {"runtime_observed": True}, self.owner_id)
                    return False
            token = body.get("nextPageToken")
            if token in (None, ""):
                break
            if not isinstance(token, str) or not token.strip() or token in pages:
                return False
            pages.add(token)
            params = {"pageToken": token}
        else:
            return False
        if rejected and not lease.get("runtime_observed"):
            self.store.update("leases", lease["id"], {"confirmed_absent": True}, self.owner_id)
        return True

    def inspect(self, handle):
        lease = self._owned(handle)
        if self._is_cli_tunnel(lease):
            if not lease.get("tunnel_endpoint"):
                lease = self._reconcile_tunnel_by_nbh(lease)
                if not lease.get("tunnel_endpoint"):
                    unknown = not self._tunnel_absent(lease)
                    return {"ready": False, "deleted": not unknown, "allocation_unknown": unknown}
            elif self._sync_tunnel_lease(lease) is None:
                return {"ready": False, "deleted": True}
            return {
                "ready": True,
                "deleted": False,
                "runtime_name": handle["runtime_name"],
                "runtime_spec": lease.get("requested_spec") or {},
                "version": "colab-cli-tunnel",
            }
        operation = self._operation(handle, lease)
        if operation is not None and operation.get("done") is not True:
            return {"ready": False, "deleted": False, "operation_pending": True}
        # A failed Operation still needs the runtime GET: a runtime that exists must be cleaned up.
        failure = self._remember_operation(lease, operation)
        response = self._request("GET", "/v1beta/" + handle["runtime_name"])
        if response.status_code == 404:
            if lease.get("shared_keepalive"):
                absent = self._rest_absent(lease, handle["runtime_name"])
                return {"ready": False, "deleted": absent, "allocation_unknown": not absent, **failure}
            # No Operation + a previously attempted create whose response was lost is ambiguous.
            unknown = (
                operation is None
                and int(lease.get("create_attempts", 0)) > 0
                and not lease.get("operation_done")
            )
            return {"ready": False, "deleted": not unknown, "allocation_unknown": unknown, **failure}
        if failure and not lease.get("shared_keepalive"):
            return {"ready": False, "deleted": False, **failure}
        runtime = self._json(response)
        if lease.get("shared_keepalive") and runtime.get("name") not in (None, handle["runtime_name"]):
            raise ColabError("运行时归属不一致")
        if lease.get("shared_keepalive") and not lease.get("runtime_observed"):
            self.store.update("leases", lease["id"], {"runtime_observed": True}, self.owner_id)
        if failure:
            return {"ready": False, "deleted": False, **failure}
        return {
            "ready": bool(runtime.get("connectionInfo")),
            "deleted": False,
            "runtime_name": handle["runtime_name"],
            "runtime_spec": runtime.get("runtimeSpec"),
            "version": runtime.get("version"),
        }

    def connection_info(self, handle):
        lease = self._owned(handle)
        if self._is_cli_tunnel(lease):
            if self._sync_tunnel_lease(lease, require_proxy=True) is None:
                raise ColabError("隧道绑定不存在")
            fresh = self._bind_tunnel(lease, lease["tunnel_endpoint"], {})
            url = fresh.get("proxy_url")
            enc_tok = fresh.get("encrypted_proxy_token")
            if not url or not enc_tok:
                raise ColabError("Colab connectionInfo 未就绪")
            return {
                "url": url,
                "token": decrypt_secret(enc_tok),
                "expire_time": fresh.get("proxy_token_expires_at"),
            }
        response = self._request("GET", "/v1beta/" + handle["runtime_name"])
        runtime = self._json(response)
        if lease.get("shared_keepalive") and (
            response.status_code != 200 or runtime.get("name") not in (None, handle["runtime_name"])
        ):
            raise ColabError("运行时归属不一致")
        info = runtime.get("connectionInfo", {})
        if not info.get("url") or not info.get("token"):
            raise ColabError("Colab connectionInfo 未就绪")
        return {"url": info["url"], "token": info["token"], "expire_time": info.get("expireTime")}

    def _check_shared_unassign(self, lease):
        # Recheck after fetching the release XSRF token. A delayed response
        # must not unassign an endpoint now owned by a different lease.
        if not self._matching_tunnel(lease):
            raise ColabError("远端隧道绑定已变更")
        current = self._bind_tunnel(lease, lease["tunnel_endpoint"], {})
        instance = self.store.get("instances", lease["instance_id"], self.owner_id)
        if (not current or current["state"] == "deleted" or not instance
                or instance.get("lease_id") != lease["id"]
                or instance.get("current_job_id") or current.get("current_job_id")
                or any(current.get(k) != lease[k] for k in ("tunnel_endpoint", "runtime_id", "request_id"))):
            raise ColabError("隧道释放租约已变更")

    def delete(self, handle, *, before_delete=None):
        lease = self._owned(handle)
        if self._is_cli_tunnel(lease):
            if not lease.get("tunnel_endpoint"):
                lease = self._reconcile_tunnel_by_nbh(lease)
                if not lease.get("tunnel_endpoint"):
                    return self._tunnel_absent(lease)
            elif self._sync_tunnel_lease(lease) is None:
                return True
            endpoint = lease["tunnel_endpoint"]
            unassign_get = self._tunnel_request("GET", f"/tun/m/unassign/{endpoint}")
            if unassign_get.status_code == 404:
                return not lease.get("shared_keepalive") or self._matching_tunnel(lease) is None
            xsrf = self._tunnel_json(unassign_get).get("token")
            if not isinstance(xsrf, str) or not xsrf:
                raise ColabError("Colab 隧道释放缺少 XSRF 令牌")

            def check_unassign():
                if lease.get("shared_keepalive"):
                    self._check_shared_unassign(lease)
                if before_delete:
                    before_delete()

            self._tunnel_request(
                "POST",
                f"/tun/m/unassign/{endpoint}",
                headers={"X-Goog-Colab-Token": xsrf},
                before_submit=check_unassign,
            )
            # The final preflight observed this lease in the list, including
            # when it was recovered by nbh only during this cleanup pass.
            return self._sync_tunnel_lease(dict(lease, tunnel_listed=True)) is None
        if lease.get("shared_keepalive") and lease.get("rest_delete_operation"):
            # Poll the acknowledged deletion, not the original creation.
            # A transient runtime 404 cannot complete a pending operation.
            name = lease["rest_delete_operation"]
            if not _OPERATION.fullmatch(name) or name == lease.get("operation_name"):
                raise ColabError("运行时删除操作不匹配")
            response = self._request("GET", "/v1/" + name)
            if response.status_code == 404:
                # Expired operation records can be retried against the same
                # owned runtime, but are not themselves release evidence.
                self.store.update("leases", lease["id"], {"rest_delete_operation": None}, self.owner_id)
                return False
            result = self._json(response)
            if result.get("name") != name or not self._matches_delete(result, lease, handle):
                raise ColabError("运行时删除操作不匹配")
            if result.get("done") is not True:
                return False
            if result.get("error"):
                self.store.update("leases", lease["id"], {"rest_delete_operation": None}, self.owner_id)
                return False
            self.store.update("leases", lease["id"], {
                "rest_delete_operation": None, "rest_delete_ack": True,
            }, self.owner_id)
            return self._request("GET", "/v1beta/" + handle["runtime_name"]).status_code == 404
        operation = self._operation(handle, lease)
        if operation is not None and operation.get("done") is not True:
            # Deleting a missing runtime during a still-pending create is not release confirmation.
            return False
        # A failed completed Operation may still have allocated transient state; GET/DELETE regardless.
        self._remember_operation(lease, operation)
        current = self._request("GET", "/v1beta/" + handle["runtime_name"])
        if current.status_code == 404:
            if lease.get("shared_keepalive") and lease.get("rest_delete_ack"):
                return True
            if (
                operation is None
                and int(lease.get("create_attempts", 0)) > 0
                and not lease.get("operation_done")
                and not lease.get("allocation_error") and not lease.get("rest_created")
                and not lease.get("runtime_observed")
            ):
                # Reconcile lost create response by looking for only our deterministic runtime metadata.
                response = self._request("GET", "/v1/operations")
                operations = self._json(response).get("operations", []) if response.status_code != 404 else []
                matches = [
                    o
                    for o in operations
                    if (o.get("metadata") or {}).get("runtime") == handle["runtime_name"]
                ]
                if not matches or any(o.get("done") is not True for o in matches):
                    return False
                if lease.get("shared_keepalive"):
                    if len(matches) != 1 or not _OPERATION.fullmatch(matches[0].get("name") or ""):
                        return False
                    name = matches[0]["name"]
                    if lease.get("operation_name") not in (None, name):
                        return False
                    lease = self.store.update("leases", lease["id"], {
                        "operation_name": name, "operation_done": True, "submit_pending": False,
                    }, self.owner_id)
                    self._remember_operation(lease, matches[0])
            if lease.get("shared_keepalive"):
                if lease.get("runtime_observed") or lease.get("allocation_error"):
                    return self._rest_absent(lease, handle["runtime_name"])
                # A successful create is positive evidence even while GET
                # cannot see the runtime. Only a named, acknowledged deletion
                # can resolve it here. Never treat allowMissing, another 404
                # or an unfinished operation as such an acknowledgement.
                if lease.get("rest_created_name") != handle["runtime_name"]:
                    return False
                return self._delete_rest_runtime(handle, lease, before_delete, strict=True)
            return True
        if lease.get("shared_keepalive") and self._json(current).get("name") not in (None, handle["runtime_name"]):
            raise ColabError("运行时归属不一致")
        if lease.get("shared_keepalive") and not lease.get("runtime_observed"):
            # Persist the positive observation before DELETE. A subsequent
            # cleanup attempt may only see 404.
            self.store.update("leases", lease["id"], {"runtime_observed": True}, self.owner_id)
        return self._delete_rest_runtime(handle, lease, before_delete)

    @staticmethod
    def _matches_delete(result, lease, handle):
        name = result.get("name")
        return bool(
            isinstance(name, str) and _OPERATION.fullmatch(name) and name != lease.get("operation_name")
            and (result.get("metadata") or {}).get("runtime") in (None, handle["runtime_name"])
            and (result.get("response") or {}).get("name") in (None, handle["runtime_name"])
        )

    def _delete_rest_runtime(self, handle, lease, before_delete, *, strict=False):
        path = "/v1beta/" + handle["runtime_name"]
        response = self._request("DELETE", path, params={"allowMissing": "false" if strict else "true"},
                                 before_submit=before_delete)
        if lease.get("shared_keepalive"):
            if response.status_code not in {200, 204}:
                return False
            if response.status_code == 200:
                result = self._json(response)
                if result and (result.get("error") or not self._matches_delete(result, lease, handle)):
                    return False
                if result and result.get("done") is not True:
                    self.store.update("leases", lease["id"], {"rest_delete_operation": result["name"]}, self.owner_id)
                    return False
            self.store.update("leases", lease["id"], {"rest_delete_ack": True}, self.owner_id)
        return self._request("GET", path).status_code == 404

    def keep_alive(self, handle: dict) -> dict:
        """Send a lightweight liveness ping for a retained warm runtime.

        Uses the official google-colab-cli tunnel keep-alive route
        ``GET /tun/m/<endpoint>/keep-alive/`` with ``X-Colab-Tunnel: Google`` for
        CLI-tunnel leases (and refreshes expiring proxy tokens), or a read-only
        ``inspect`` check for Web-OAuth REST runtimes.
        """
        lease = self._owned(handle)
        now = time.time()
        if self._is_cli_tunnel(lease):
            endpoint = lease.get("tunnel_endpoint")
            if not endpoint:
                return {"alive": False, "deleted": self._tunnel_absent(lease), "method": "tunnel_keepalive"}
            if lease.get("shared_keepalive") and self._sync_tunnel_lease(lease) is None:
                return {"alive": False, "deleted": True, "method": "tunnel_keepalive"}
            response = self._tunnel_request(
                "GET",
                f"/tun/m/{endpoint}/keep-alive/",
                headers={"X-Colab-Tunnel": "Google"},
            )
            if response.status_code == 404:
                matched = self._sync_tunnel_lease(lease)
                if matched is None:
                    return {"alive": False, "deleted": True, "method": "tunnel_keepalive"}
            exp = float(lease.get("proxy_token_expires_at") or 0)
            if exp == 0 or exp <= now + 300:
                matched = self._sync_tunnel_lease(lease)
                if matched is None:
                    return {"alive": False, "deleted": True, "method": "tunnel_keepalive"}
            self.store.update(
                "leases",
                lease["id"],
                {"last_keepalive_at": now, "last_seen": now},
                self.owner_id,
            )
            return {"alive": True, "deleted": False, "method": "tunnel_keepalive"}
        status = self.inspect(handle)
        if status.get("deleted"):
            return {"alive": False, "deleted": True, "method": "rest_inspect"}
        if lease.get("shared_keepalive") and status.get("allocation_unknown"):
            return {"alive": False, "deleted": False, "method": "rest_inspect"}
        self.store.update(
            "leases",
            lease["id"],
            {"last_keepalive_at": now, "last_seen": now},
            self.owner_id,
        )
        return {"alive": True, "deleted": False, "method": "rest_inspect"}
