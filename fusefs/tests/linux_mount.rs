// Modified from openai/mcpfs (Apache-2.0); see CHANGES.md.
use std::path::Path;
use std::process::Command;

use anyhow::{Result, ensure};

fn check(script: &str, server: &str) -> Result<()> {
    let package = Path::new(env!("CARGO_MANIFEST_DIR"));
    let status = Command::new("python3")
        .arg(package.join(script))
        .arg(env!("CARGO_BIN_EXE_mcpfs-fusefs"))
        .arg("python3")
        .arg(package.join(server))
        .status()?;
    ensure!(status.success(), "{script} failed");
    Ok(())
}

#[test]
#[ignore = "requires /dev/fuse and fusermount3"]
fn mounted_filesystem() -> Result<()> {
    check("tests/mounted.py", "../tests/mcp_server.py")
}

#[test]
#[ignore = "requires /dev/fuse and fusermount3"]
fn run_and_search_edge_cases() -> Result<()> {
    check("tests/edge.py", "tests/edge_server.py")
}
