from pathlib import Path
import textwrap
import pytest
from docktarr.yaml_config import load_yaml_config, YamlConfig


def test_returns_empty_when_file_missing(tmp_path):
    cfg = load_yaml_config(tmp_path / "missing.yaml")
    assert cfg == YamlConfig()


def test_parses_hw_capability_section(tmp_path):
    p = tmp_path / "docktarr.yaml"
    p.write_text(
        textwrap.dedent("""
        hw_capability:
          enabled: true
          schedule: "0 3 * * *"
          hosts:
            - name: zion
              ssh_ref: zion_sudo
    """)
    )
    cfg = load_yaml_config(p)
    assert cfg.hw_capability is not None
    assert cfg.hw_capability.enabled is True
    assert cfg.hw_capability.schedule == "0 3 * * *"
    assert len(cfg.hw_capability.hosts) == 1
    assert cfg.hw_capability.hosts[0].name == "zion"
    assert cfg.hw_capability.hosts[0].ssh_ref == "zion_sudo"


def test_parses_media_container_audit_section(tmp_path):
    p = tmp_path / "docktarr.yaml"
    p.write_text(
        textwrap.dedent("""
        media_container_audit:
          enabled: true
          schedule: "0 */4 * * *"
          containers:
            - name: Plex
              host: zion
              kind: plex
              expected_devices: ["/dev/dri"]
              auto_remediate: false
              pref_file: "/config/Library/Application Support/Plex Media Server/Preferences.xml"
              required_prefs:
                HardwareAcceleratedCodecs: "1"
    """)
    )
    cfg = load_yaml_config(p)
    assert cfg.media_container_audit is not None
    c = cfg.media_container_audit.containers[0]
    assert c.name == "Plex"
    assert c.kind == "plex"
    assert c.expected_devices == ["/dev/dri"]
    assert c.required_prefs == {"HardwareAcceleratedCodecs": "1"}


def test_parses_permission_health_section(tmp_path):
    p = tmp_path / "docktarr.yaml"
    p.write_text(
        textwrap.dedent("""
        permission_health:
          enabled: true
          schedule: "0 3 * * *"
          paths:
            - name: "Plex Movies"
              path: "/data/Video/Movies"
              expected_uid: 1026
              expected_gid: 100
              expected_mode_min: "0644"
              auto_fix: false
              max_drift_pct: 5.0
          fix_host: "megacity"
          fix_path_translation:
            "/data/Video": "/share/CACHEDEV1_DATA/Media/Video"
          fix_credential_ref: "megacity_sudo"
    """)
    )
    cfg = load_yaml_config(p)
    ph = cfg.permission_health
    assert ph.paths[0].expected_uid == 1026
    assert ph.paths[0].auto_fix is False
    assert ph.fix_path_translation["/data/Video"] == "/share/CACHEDEV1_DATA/Media/Video"


def test_parses_saga_collections_section(tmp_path):
    p = tmp_path / "docktarr.yaml"
    p.write_text(
        textwrap.dedent("""
        saga_collections:
          enabled: true
          threshold: 1
          acquisition:
            mode: full-auto
            max_grabs_per_run: 5
            quality_profile: "HD-1080p"
            root_folder: "/movies"
            order: popularity
          collections:
            prune_unowned: true
            owned_tag: "docktarr:saga"
          servers:
            plex:
              enabled: true
              url: "https://watch.matrixmedia.fun"
              token_env: "PLEX_TOKEN"
              movie_section: "Movies"
            jellyfin:
              enabled: true
              url: "http://10.0.0.111:8096"
              api_key_env: "JELLYFIN_API_KEY"
              movie_library: "Movies"
    """)
    )
    cfg = load_yaml_config(p)
    sc = cfg.saga_collections
    assert sc is not None
    assert sc.enabled is True
    assert sc.threshold == 1
    assert sc.acquisition_mode == "full-auto"
    assert sc.max_grabs_per_run == 5
    assert sc.order == "popularity"
    assert sc.prune_unowned is True
    assert sc.owned_tag == "docktarr:saga"
    assert sc.plex.enabled is True
    assert sc.plex.url == "https://watch.matrixmedia.fun"
    assert sc.plex.token_env == "PLEX_TOKEN"
    assert sc.plex.movie_section == "Movies"
    # api_key_env maps onto the shared token_env field
    assert sc.jellyfin.token_env == "JELLYFIN_API_KEY"
    assert sc.jellyfin.movie_section == "Movies"


def test_saga_collections_defaults_to_monitor_only(tmp_path):
    p = tmp_path / "docktarr.yaml"
    p.write_text("saga_collections:\n  enabled: true\n")
    cfg = load_yaml_config(p)
    # SAFE default: no acquisition block → monitor-only, not full-auto.
    assert cfg.saga_collections.acquisition_mode == "monitor-only"
    assert cfg.saga_collections.max_grabs_per_run == 20


def test_raises_on_invalid_yaml(tmp_path):
    p = tmp_path / "bad.yaml"
    p.write_text("this: [: not valid")
    with pytest.raises(ValueError):
        load_yaml_config(p)
