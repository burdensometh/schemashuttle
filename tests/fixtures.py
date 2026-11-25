from __future__ import annotations

from copy import deepcopy


DEPLOYMENT = {
    "apiVersion": "apps/v1",
    "kind": "Deployment",
    "metadata": {"name": "web", "namespace": "demo", "labels": {"app": "web"}},
    "spec": {
        "replicas": 2,
        "revisionHistoryLimit": 4,
        "template": {
            "metadata": {"labels": {"app": "web"}},
            "spec": {
                "containers": [
                    {
                        "name": "web",
                        "image": "example/web:1",
                        "env": [{"name": "MODE", "value": "safe"}, {"name": "DEBUG", "value": "0"}],
                        "ports": [{"name": "http", "containerPort": 8080, "protocol": "TCP"}],
                        "args": ["serve"],
                    },
                    {"name": "metrics", "image": "example/metrics:1", "ports": [{"name": "metrics", "containerPort": 9090}]},
                ],
                "volumes": [{"name": "settings", "configMap": {"name": "web-config"}}],
            },
        },
    },
}

CONFIG_MAP = {
    "apiVersion": "v1", "kind": "ConfigMap",
    "metadata": {"name": "web-config", "namespace": "demo"},
    "data": {"mode": "safe"},
}

SECRET = {
    "apiVersion": "v1", "kind": "Secret",
    "metadata": {"name": "web-secret", "namespace": "demo"},
    "data": {"token": "c2VjcmV0"},
}


def deployment():
    return deepcopy(DEPLOYMENT)


def config_map():
    return deepcopy(CONFIG_MAP)


def secret():
    return deepcopy(SECRET)

