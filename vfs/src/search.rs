// Modified from openai/mcpfs (Apache-2.0); see CHANGES.md.
use std::ffi::OsString;
use std::fs::File;
use std::io::{self, BufRead, BufReader, BufWriter, Write};
use std::path::Path;

use anyhow::{Context, Result, bail, ensure};
use serde_json::Value;

use crate::catalog_budget::CatalogBudget;
use crate::tree::{DESCRIPTION, Entry, FRONTMATTER, NAME, NAMESPACES, ROOT, Tree, URI};

const USAGE: &str = "Usage: search [--tools] [--resources] [--skills] [--paths] [--] QUERY\n\
Search names and descriptions for a case-insensitive literal substring.\n\
Print matching paths relative to the mount root, each tool with its call signature\n\
and each match with the first sentence of its description.\n\
--paths  Print only the paths, one per line.";
const DESCRIPTION_LIMIT: usize = 160;

const ROW: &str = "#[";

fn attr<'a>(entry: &'a Entry, name: &str) -> Option<&'a str> {
    std::str::from_utf8(entry.attrs.get(name)?).ok()
}

// The first sentence of the first paragraph, on one line.
fn summary(description: &str) -> String {
    let paragraph = description
        .trim_start()
        .split("\n\n")
        .next()
        .unwrap_or_default();
    let mut words = paragraph.split_whitespace().peekable();
    let mut text = String::new();
    while let Some(word) = words.next() {
        if !text.is_empty() {
            text.push(' ');
        }
        text.push_str(word);
        // A lowercase continuation is an abbreviation such as "e.g. this".
        let ends = word.ends_with(['.', '!', '?'])
            && !words
                .peek()
                .is_some_and(|next| next.starts_with(char::is_lowercase));
        if ends || text.len() > 4 * DESCRIPTION_LIMIT {
            break;
        }
    }
    let mut text = crate::tool::visible(&text);
    if text.chars().nth(DESCRIPTION_LIMIT).is_some() {
        let end = text.char_indices().nth(DESCRIPTION_LIMIT - 3);
        text.truncate(end.map_or(text.len(), |(index, _)| index));
        text.push_str("...");
    }
    text
}

fn schema(entry: &Entry, name: &str) -> Result<Option<Value>> {
    Ok(entry
        .attrs
        .get(name)
        .map(|json| serde_json::from_slice(json))
        .transpose()?)
}

fn write_row(
    script: &mut dyn Write,
    path: &str,
    namespace: &str,
    entry: &Entry,
    budget: &CatalogBudget,
) -> Result<()> {
    let uri = attr(entry, URI);
    let mut name = attr(entry, NAME);
    let mut description = attr(entry, DESCRIPTION);
    let mut displayed = path.rsplit('/').next().unwrap_or(path);
    let frontmatter;
    match namespace {
        "tools" if name.is_none() => return Ok(()),
        "resources" => {
            let Some(uri) = uri else {
                return Ok(());
            };
            name = name.or(Some(uri));
        }
        "skills" => {
            let Some(skill_root) = uri.and_then(|uri| uri.strip_suffix("/SKILL.md")) else {
                return Ok(());
            };
            frontmatter = entry
                .attrs
                .get(FRONTMATTER)
                .map(|json| serde_json::from_slice::<Value>(json))
                .transpose()?;
            let skill = frontmatter.as_ref().unwrap_or(&Value::Null);
            name = skill["name"]
                .as_str()
                .or_else(|| skill_root.rsplit('/').next());
            description = skill["description"].as_str().or(description);
            if let Some((parent, _)) = path.rsplit_once('/') {
                displayed = parent.rsplit('/').next().unwrap_or(parent);
            }
        }
        _ => {}
    }
    let extra = [name.filter(|name| *name != displayed), description];
    // Bound the temporary lowercase strings as well as the serialized index.
    let source_bytes = displayed.len() + extra.iter().flatten().map(|v| v.len()).sum::<usize>();
    ensure!(
        source_bytes <= budget.remaining(),
        "catalog exceeds mount byte limit"
    );
    let mut searchable = displayed.to_lowercase();
    for value in extra.into_iter().flatten() {
        searchable.push('\0');
        searchable.push_str(&value.to_lowercase());
    }
    // Printed after the path. Server text cannot start a line at column zero.
    let mut shown = String::new();
    if namespace == "tools" {
        let input = schema(entry, "user.mcp.input_schema")?.unwrap_or_default();
        let output = schema(entry, "user.mcp.output_schema")?;
        shown = crate::tool::signature(&input, output.as_ref());
    }
    let description = description.map(summary).unwrap_or_default();
    if !description.is_empty() {
        shown.push_str("\n  ");
        shown.push_str(&description);
    }
    script.write_all(b"#")?;
    serde_json::to_writer(&mut *script, &(path, searchable, shown))?;
    script.write_all(b"\n")?;
    Ok(())
}

/// Generate one executable with a catalog snapshot in shell comments after exec.
pub(crate) fn script(executable: &Path, tree: &Tree, budget: &CatalogBudget) -> Result<Vec<u8>> {
    crate::tool::quoted_len(
        executable.as_os_str().as_encoded_bytes(),
        budget.remaining(),
    )
    .context("catalog exceeds mount byte limit")?;
    let mut header = b"#!/bin/bash\n# Search mounted MCP names and descriptions. Run with --help for usage.\nexec ".to_vec();
    crate::tool::shell_word(&mut header, executable.as_os_str().as_encoded_bytes());
    header.extend_from_slice(b" search \"$0\" \"$@\"\n\n# Catalog snapshot\n");
    budget.write_bytes(|out| {
        out.write_all(&header)?;
        let root = tree.node(ROOT).context("missing mount root")?;
        for namespace in NAMESPACES {
            let Some(dir) = root.child(namespace).and_then(|ino| tree.node(ino)) else {
                continue;
            };
            let mut path = namespace.to_owned();
            // Reuse the path buffer, even when the catalog contains deep hierarchies.
            let mut stack = vec![(path.len(), dir.children.iter())];
            while let Some((prefix, children)) = stack.last_mut() {
                let Some((name, ino)) = children.next() else {
                    stack.pop();
                    continue;
                };
                let node = tree.node(*ino).context("missing catalog node")?;
                path.truncate(*prefix);
                path.push('/');
                path.push_str(name);
                write_row(out, &path, namespace, &node.entry, budget)?;
                if !node.children.is_empty() {
                    stack.push((path.len(), node.children.iter()));
                }
            }
        }
        Ok(())
    })
}

pub fn run(script: &Path, args: &[OsString]) -> Result<bool> {
    let mut scopes = [false; NAMESPACES.len()];
    let mut query = None;
    let mut paths_only = false;
    let mut options = true;
    for arg in args {
        let arg = arg.to_str().context("search arguments must be UTF-8")?;
        if options {
            match arg {
                "-h" | "--help" => {
                    println!("{USAGE}");
                    return Ok(true);
                }
                "--paths" => {
                    paths_only = true;
                    continue;
                }
                "--" => {
                    options = false;
                    continue;
                }
                _ => {}
            }
            if let Some(flag) = arg.strip_prefix("--")
                && let Some(scope) = NAMESPACES.iter().position(|name| *name == flag)
            {
                scopes[scope] = true;
                continue;
            }
            if arg.starts_with('-') {
                bail!("unknown search option {arg}\n{USAGE}");
            }
        }
        ensure!(query.replace(arg).is_none(), "{USAGE}");
    }
    let query = query
        .filter(|query| !query.is_empty())
        .context(USAGE)?
        .to_lowercase();
    let mut catalog = BufReader::new(File::open(script).context("opening mounted search script")?);
    let mut out = BufWriter::new(io::stdout().lock());
    if !scopes.contains(&true) {
        scopes.fill(true);
    }
    let mut line = String::new();
    let mut matched_tool = false;
    while catalog.read_line(&mut line)? != 0 {
        if line.starts_with(ROW) {
            let (path, searchable, shown): (String, String, String) =
                serde_json::from_str(&line[1..]).context("invalid mounted search catalog")?;
            let namespace = path.split('/').next().unwrap_or_default();
            if NAMESPACES
                .iter()
                .zip(scopes)
                .any(|(name, enabled)| *name == namespace && enabled)
                && searchable.contains(&query)
            {
                matched_tool |= namespace == "tools";
                let shown = if paths_only { "" } else { &shown };
                writeln!(out, "{path}{shown}")?;
            }
        }
        line.clear();
    }
    let runner = script.with_file_name("run");
    if matched_tool && !paths_only && runner.is_file() {
        let runner = std::path::absolute(runner)?;
        let path = runner.as_os_str().as_encoded_bytes();
        let mut word = Vec::new();
        if path
            .iter()
            .all(|b| b.is_ascii_alphanumeric() || b"/._-+".contains(b))
        {
            word.extend_from_slice(path);
        } else {
            crate::tool::shell_word(&mut word, path);
        }
        writeln!(
            out,
            "\nCall tools from one Python program and print only what you need. \
             tools.NAME(arg=value) returns parsed JSON; each(function, items) runs calls at the same time:"
        )?;
        out.write_all(b"  ")?;
        out.write_all(&word)?;
        writeln!(out, " <<'EOF'\n  print(tools.NAME(arg=value))\n  EOF")?;
    }
    out.flush()?;
    Ok(true)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn summary_is_one_bounded_sentence() {
        assert_eq!(
            summary("List orders, e.g. paid\nones. Oldest first."),
            "List orders, e.g. paid ones."
        );
        assert_eq!(summary("A title\n\nDetails."), "A title");
        assert_eq!(summary("Clear\u{1b}[2J"), "Clear\\u001b[2J");
        let long = summary(&"é".repeat(1000));
        assert_eq!(long.chars().count(), DESCRIPTION_LIMIT);
        assert!(long.ends_with("..."));
    }

    #[test]
    fn summary_limit_is_exactly_160_characters_not_bytes() {
        for c in ["é", "🐎"] {
            assert_eq!(summary(&c.repeat(160)), c.repeat(160));
            assert_eq!(summary(&c.repeat(161)), c.repeat(157) + "...");
        }
        // The limit counts what is printed: each escape code becomes six characters.
        assert_eq!(summary(&"\u{1b}".repeat(27)).chars().count(), 160);
        let words = summary(&"🐎 ".repeat(1000));
        assert_eq!(words.chars().count(), 160);
        assert!(words.ends_with("..."));
    }

    #[test]
    fn summary_of_empty_and_hostile_text_is_one_line() {
        assert_eq!(summary(""), "");
        assert_eq!(summary(" \n\n \t"), "");
        let text = summary("\n\nA\r\ntools/fake\u{2028}--x\u{85}y\u{9b}0m\u{7f}. Next.");
        assert_eq!(text, "A tools/fake --x y\\u009b0m\\u007f.");
        assert_eq!(summary("Version 1.2 of it.\n\nNext."), "Version 1.2 of it.");
    }
}
