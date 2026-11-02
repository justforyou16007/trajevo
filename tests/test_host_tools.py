import json
from pathlib import Path

import pytest

from trajevo.config import ConfigError
from trajevo.host import setup_host, tools, web_assets


def cli_package(root, version="0.11.2"):
    root.mkdir(parents=True)
    (root / "package.json").write_text(json.dumps({"name":"@getpaseo/cli","version":version}))
    (root / "bin").mkdir()
    (root / "bin/paseo").write_text("// installed CLI")
    return root


def executable_path(monkeypatch, executable, node="node"):
    monkeypatch.setattr("trajevo.host.shutil.which", lambda name: node if name=="node" else str(executable) if name=="paseo" and executable else None)


def test_global_windows_npm_shim_uses_matching_nested_sdk_without_private_install(tmp_path, monkeypatch):
    prefix=tmp_path/"npm"
    root=cli_package(prefix/"node_modules/@getpaseo/cli")
    shim=prefix/"paseo.cmd"
    shim.touch()
    executable_path(monkeypatch,shim)
    monkeypatch.setattr("trajevo.host.tools_dir",lambda:tmp_path/"not-installed")
    seen=[]
    expected=(["node",str(root/"bin/paseo")],root/"node_modules/@getpaseo/client/dist/index.js",root/"web")
    def resolve(node, candidate):
        seen.append(candidate)
        assert candidate==root
        return expected
    monkeypatch.setattr("trajevo.host._package_tools",resolve)
    assert tools()==expected and seen==[root]


def test_posix_global_symlink_layout_is_discovered(tmp_path, monkeypatch):
    root=cli_package(tmp_path/"lib/node_modules/@getpaseo/cli")
    executable_path(monkeypatch,root/"bin/paseo")
    expected=(["node",str(root/"bin/paseo")],root/"client",root/"web")
    monkeypatch.setattr("trajevo.host._package_tools",lambda node,candidate:expected if candidate==root else pytest.fail("wrong package"))
    assert tools()==expected


def test_managed_runtime_remains_a_fallback(tmp_path, monkeypatch):
    cache=tmp_path/"managed"
    root=cli_package(cache/"node_modules/@getpaseo/cli", "0.14.0")
    executable_path(monkeypatch,None)
    monkeypatch.setattr("trajevo.host.tools_dir",lambda:cache)
    expected=(["node",str(root/"bin/paseo")],root/"client",root/"web")
    monkeypatch.setattr("trajevo.host._package_tools",lambda node,candidate:expected)
    assert tools()==expected


def test_missing_node_and_incomplete_paseo_have_distinct_errors(tmp_path, monkeypatch):
    shim=tmp_path/"paseo.cmd"
    executable_path(monkeypatch,shim,node=None)
    with pytest.raises(ConfigError,match="Node.js is not on PATH"):
        tools()
    executable_path(monkeypatch,shim)
    monkeypatch.setattr("trajevo.host.tools_dir",lambda:tmp_path/"absent")
    with pytest.raises(ConfigError,match="Paseo is on PATH.*npm package/SDK"):
        tools()


async def test_setup_reuses_global_install_and_writes_only_user_cache(tmp_path, monkeypatch):
    root=cli_package(tmp_path/"global/node_modules/@getpaseo/cli")
    source=root/"web"
    source.mkdir()
    (source/"index.html").write_text("<html>Native Paseo</html>")
    executable_path(monkeypatch,root/"bin/paseo")
    monkeypatch.setattr("trajevo.host.tools_dir",lambda:tmp_path/"cache/paseo-0.14.0")
    monkeypatch.setattr("trajevo.host.tools",lambda:(["node",str(root/"bin/paseo")],root/"client",source))
    async def forbidden(*args,**kwargs):
        pytest.fail("existing Paseo must not trigger npm installation")
    monkeypatch.setattr("trajevo.host.run",forbidden)
    result=await setup_host()
    assert result=={"version":"0.11.2","path":str(root)}
    page=web_assets(source)
    assert page.is_relative_to(tmp_path/"cache")
    assert (page/"index.html").read_text()=="<html>Native Paseo</html>"
    assert (page/"trajevo-connect.html").is_file()
    assert not (source/"trajevo-connect.html").exists()
    assert web_assets(source)==page
