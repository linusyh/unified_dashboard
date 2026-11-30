from __future__ import annotations

import sys
from typing import Any, Iterator

import docker
from docker.errors import DockerException, NotFound


VALID_ACTIONS = {"start", "stop", "restart"}


_HINT = (
    "Start Docker Desktop, OrbStack or Colima (set DOCKER_HOST if its socket is not /var/run/docker.sock)."
    if sys.platform == "darwin"
    else "Ensure dockerd is running (`sudo systemctl start docker`) and your user is in the `docker` group."
)


class DockerService:
    def _client(self) -> docker.DockerClient:
        return docker.from_env(timeout=3)

    def _unavailable(self, exc: Exception) -> dict[str, Any]:
        return {
            "available": False,
            "error": str(exc),
            "hint": _HINT,
            "containers": [],
        }

    def list_containers(self, include_all: bool = True) -> dict[str, Any]:
        try:
            client = self._client()
        except Exception as exc:
            return self._unavailable(exc)

        try:
            items = client.containers.list(all=include_all)
            containers: list[dict[str, Any]] = []
            for c in items:
                attrs = c.attrs or {}
                state = attrs.get("State") or {}
                net = attrs.get("NetworkSettings") or {}
                raw_ports = net.get("Ports") or {}
                ports: list[str] = []
                for container_port, bindings in raw_ports.items():
                    if bindings:
                        for b in bindings:
                            host_ip = b.get("HostIp") or "0.0.0.0"
                            host_port = b.get("HostPort") or ""
                            ports.append(f"{host_ip}:{host_port}->{container_port}")
                    else:
                        ports.append(container_port)

                image_tags = c.image.tags if c.image and getattr(c.image, "tags", None) else []
                image_name = image_tags[0] if image_tags else (attrs.get("Config", {}).get("Image") or "unknown")

                containers.append(
                    {
                        "id": c.short_id,
                        "full_id": c.id,
                        "name": c.name,
                        "image": image_name,
                        "status": c.status,
                        "health": (state.get("Health") or {}).get("Status"),
                        "started_at": state.get("StartedAt"),
                        "ports": ports,
                    }
                )

            containers.sort(key=lambda x: (x["status"] != "running", x["name"]))
            return {"available": True, "error": None, "hint": None, "containers": containers}
        except (DockerException, Exception) as exc:
            return self._unavailable(exc)
        finally:
            try:
                client.close()
            except Exception:
                pass

    def get_stats(self, container_id: str) -> dict[str, Any]:
        client = self._client()
        try:
            container = client.containers.get(container_id)
            raw = container.stats(stream=False)
            cpu_stats = raw.get("cpu_stats") or {}
            precpu_stats = raw.get("precpu_stats") or {}

            cpu_delta = (cpu_stats.get("cpu_usage", {}).get("total_usage", 0)) - (
                precpu_stats.get("cpu_usage", {}).get("total_usage", 0)
            )
            system_delta = (cpu_stats.get("system_cpu_usage", 0)) - (
                precpu_stats.get("system_cpu_usage", 0)
            )
            online_cpus = cpu_stats.get("online_cpus") or len(
                cpu_stats.get("cpu_usage", {}).get("percpu_usage") or [1]
            )
            cpu_percent = 0.0
            if system_delta > 0 and cpu_delta > 0:
                cpu_percent = round((cpu_delta / system_delta) * online_cpus * 100.0, 2)

            mem_stats = raw.get("memory_stats") or {}
            mem_usage = mem_stats.get("usage", 0)
            mem_limit = mem_stats.get("limit", 0)
            mem_percent = round((mem_usage / mem_limit) * 100.0, 2) if mem_limit > 0 else 0.0

            return {
                "id": container.short_id,
                "name": container.name,
                "cpu_percent": cpu_percent,
                "memory_usage_bytes": mem_usage,
                "memory_limit_bytes": mem_limit,
                "memory_percent": mem_percent,
            }
        finally:
            client.close()

    def run_action(self, container_id: str, action: str) -> dict[str, Any]:
        if action not in VALID_ACTIONS:
            raise ValueError(f"Unsupported Docker action: {action}")
        client = self._client()
        try:
            container = client.containers.get(container_id)
            if action == "start":
                container.start()
            elif action == "stop":
                container.stop(timeout=10)
            elif action == "restart":
                container.restart(timeout=10)
            container.reload()
            return {"ok": True, "id": container.short_id, "name": container.name, "status": container.status}
        except NotFound as exc:
            raise KeyError(f"Container not found: {container_id}") from exc
        finally:
            client.close()

    def iter_logs(self, container_id: str, tail: int = 200) -> tuple[docker.DockerClient, Iterator[bytes]]:
        client = self._client()
        container = client.containers.get(container_id)
        stream = container.logs(stream=True, follow=True, tail=tail, timestamps=True)
        return client, stream

    def list_images(self) -> dict[str, Any]:
        try:
            client = self._client()
        except Exception as exc:
            return {"available": False, "error": str(exc), "images": []}

        try:
            raw_images = client.images.list()
            images: list[dict[str, Any]] = []
            for img in raw_images:
                attrs = img.attrs or {}
                tags = list(img.tags or [])
                short_id = (img.short_id or "").replace("sha256:", "")
                images.append(
                    {
                        "id": short_id,
                        "full_id": img.id,
                        "tags": tags if tags else ["<none>:<none>"],
                        "size_bytes": int(attrs.get("Size") or 0),
                        "created": attrs.get("Created"),
                        "architecture": attrs.get("Architecture"),
                    }
                )
            images.sort(key=lambda x: x["tags"][0])
            return {"available": True, "error": None, "images": images}
        except (DockerException, Exception) as exc:
            return {"available": False, "error": str(exc), "images": []}
        finally:
            try:
                client.close()
            except Exception:
                pass

    def remove_image(self, image_id: str, force: bool = False) -> dict[str, Any]:
        client = self._client()
        try:
            client.images.remove(image=image_id, force=force)
            return {"ok": True, "id": image_id}
        except NotFound as exc:
            raise KeyError(f"Image not found: {image_id}") from exc
        finally:
            client.close()

    def list_volumes(self) -> dict[str, Any]:
        try:
            client = self._client()
        except Exception as exc:
            return {"available": False, "error": str(exc), "volumes": []}

        try:
            raw_vols = client.volumes.list()
            volumes: list[dict[str, Any]] = []
            for vol in raw_vols:
                attrs = vol.attrs or {}
                volumes.append(
                    {
                        "name": vol.name,
                        "driver": attrs.get("Driver") or "local",
                        "mountpoint": attrs.get("Mountpoint") or "",
                        "created_at": attrs.get("CreatedAt"),
                        "scope": attrs.get("Scope") or "local",
                        "labels": attrs.get("Labels") or {},
                    }
                )
            volumes.sort(key=lambda x: x["name"])
            return {"available": True, "error": None, "volumes": volumes}
        except (DockerException, Exception) as exc:
            return {"available": False, "error": str(exc), "volumes": []}
        finally:
            try:
                client.close()
            except Exception:
                pass

    def remove_volume(self, volume_name: str, force: bool = False) -> dict[str, Any]:
        client = self._client()
        try:
            vol = client.volumes.get(volume_name)
            vol.remove(force=force)
            return {"ok": True, "name": volume_name}
        except NotFound as exc:
            raise KeyError(f"Volume not found: {volume_name}") from exc
        finally:
            client.close()


docker_service = DockerService()
