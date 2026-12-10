from .base import Driver, DriverError


HAAS_MTCONNECT_PORT = 8082


def make_driver(cfg: dict) -> Driver:
    control = cfg.get("control", "").lower()
    if control in ("siemens", "sinumerik", "opcua"):
        from .siemens_opcua import SiemensOpcUaDriver
        return SiemensOpcUaDriver(cfg)
    if control in ("heidenhain", "tnc", "lsv2", "dnc"):
        from .heidenhain_lsv2 import HeidenhainLsv2Driver
        return HeidenhainLsv2Driver(cfg)
    if control in ("fanuc", "focas"):
        from .fanuc_focas import FanucFocasDriver
        return FanucFocasDriver(cfg)
    if control in ("dmgmdc", "mdc", "dmg"):
        from .dmg_mdc import DmgMdcDriver
        return DmgMdcDriver(cfg)
    if control in ("haas", "haasmdc"):
        if str(cfg.get("protocol") or "mdc").lower() == "mtconnect":
            # Haas NGC built-in MTConnect agent (port 8082): the MTConnect driver with the Haas differences
            from .haas_mtconnect import HaasMTConnectDriver
            return HaasMTConnectDriver({**cfg, "port": cfg.get("port") or HAAS_MTCONNECT_PORT})
        from .haas_mdc import HaasMdcDriver
        return HaasMdcDriver(cfg)
    if control in ("mtconnect", "mtc"):
        from .mtconnect import MTConnectDriver
        return MTConnectDriver(cfg)
    if control in ("bambu", "bambulab"):
        from .bambu_mqtt import BambuMqttDriver
        return BambuMqttDriver(cfg)
    if control in ("simulator", "sim"):
        from .simulator import SimulatedDriver
        return SimulatedDriver(cfg)
    raise ValueError(f"unknown control type '{control}' for machine {cfg.get('id')}")
