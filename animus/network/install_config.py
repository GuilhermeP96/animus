"""Apply an already validated Hub bootstrap credential to a native peer."""

import os

from ..config import AnimusConfig


def configure():
    path = AnimusConfig().config_path
    if path.is_symlink():
        raise ValueError("The peer configuration cannot be a symlink.")
    config = AnimusConfig.load()
    if config.node_role != "peer":
        raise ValueError("This installer is only for a peer configuration.")
    node_id = os.environ["ANIMUS_NODE_ID"]
    if path.exists() and config.node_id != node_id:
        raise ValueError("This installation belongs to another Node ID. Use its maintenance kit.")
    hub_url = os.environ["ANIMUS_HUB_URL"]
    previous_hub = config.hub_url
    config.hub_url = hub_url
    config.server_secret = os.environ["ANIMUS_SERVER_SECRET"]
    config.node_id = node_id
    config.node_name = os.environ.get("ANIMUS_NODE_NAME") or config.node_name
    access_id = os.environ.get("ANIMUS_CF_ACCESS_CLIENT_ID")
    access_secret = os.environ.get("ANIMUS_CF_ACCESS_CLIENT_SECRET")
    if (access_id and access_secret) or previous_hub != hub_url:
        config.cf_access_client_id = access_id or ""
        config.cf_access_client_secret = access_secret or ""
    config.save()


if __name__ == "__main__":
    configure()
