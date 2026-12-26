// Added to openai/mcpfs (Apache-2.0); see CHANGES.md.
//! One-line call signatures for `search`. Schemas come from the server, so the
//! line, the recursion and the schema work are all bounded.

use std::collections::BTreeSet;
use std::fmt::{self, Write};

use serde_json::Value;

use super::help::{self, Work, visible};
use super::{OPTION_LIMIT, is_option_name, option_table};

const SIGNATURE_LIMIT: usize = 400;
const ENUM_LIMIT: usize = 6;
const OBJECT_LEVELS: usize = 2;
// Bounds chains of arrays and references, which may be recursive.
const DEPTH_LIMIT: usize = 8;
const POINTER_LIMIT: usize = 1024;

struct Line {
    text: String,
    left: usize,
}

// Stop formatting as soon as the line is full.
impl Write for Line {
    fn write_str(&mut self, text: &str) -> fmt::Result {
        for c in text.chars() {
            let Some(left) = self.left.checked_sub(1) else {
                self.text.push_str("...");
                return Err(fmt::Error);
            };
            self.left = left;
            self.text.push(c);
        }
        Ok(())
    }
}

/// Return the text following a tool's path, including its leading space.
pub(crate) fn signature(input: &Value, output: Option<&Value>) -> String {
    let mut line = Line {
        text: String::new(),
        left: SIGNATURE_LIMIT,
    };
    // An error only means that the line is full.
    let _ = arguments(&mut line, input).and_then(|()| match output {
        Some(output) if !output.is_null() => {
            line.write_str(" -> ")?;
            shape(&mut line, output, output, 0, 0)
        }
        _ => Ok(()),
    });
    line.text
}

fn arguments(out: &mut Line, schema: &Value) -> fmt::Result {
    // Offer named options only when the generated script accepts them.
    let Some(options) = help::option_types(schema, OPTION_LIMIT)
        .filter(|options| option_table(&options.fields, &options.fallback, OPTION_LIMIT).is_some())
    else {
        return out.write_str(" JSON");
    };
    let mut work = Work(Some(OPTION_LIMIT));
    let clauses = help::clauses(schema, &mut work).ok_or(fmt::Error)?;
    let properties = help::properties(&clauses, &mut work).ok_or(fmt::Error)?;
    let required: BTreeSet<&str> = clauses
        .iter()
        .flat_map(|schema| schema["required"].as_array().into_iter().flatten())
        .filter_map(Value::as_str)
        .collect();
    if required.is_empty() && options.fields.is_empty() && !help::defaults_to_empty_object(schema) {
        return out.write_str(" JSON");
    }
    let optional = options
        .fields
        .keys()
        .filter(|name| !required.contains(*name));
    for &name in required.iter().chain(optional) {
        let hint = options.fields.get(name).unwrap_or(&options.fallback);
        let (open, close) = if required.contains(name) {
            ("", "")
        } else {
            ("[", "]")
        };
        write!(out, " {open}")?;
        // An escaped character cannot be typed back, so such a name needs JSON.
        let hidden = |c: char| c.is_control() || help::is_layout(c);
        if matches!(hint.as_str(), "json-only" | "forbidden")
            || !is_option_name(name)
            || name.contains(hidden)
        {
            write!(out, "{}:JSON", visible(name))?;
        } else {
            if matches!(name, "help" | "pretty") {
                out.write_str("-- ")?;
            }
            out.write_str("--")?;
            let bare = |c: char| c.is_alphanumeric() || "_-.:/+@%,".contains(c);
            if name.chars().all(bare) {
                out.write_str(name)?;
            } else {
                write!(out, "'{}'", name.replace('\'', r"'\''"))?;
            }
            out.write_char(' ')?;
            let values = properties
                .get(name)
                .and_then(|specs| specs.iter().find_map(|spec| enum_values(spec, schema)));
            match values {
                Some(values)
                    if (1..=ENUM_LIMIT).contains(&values.len())
                        && values.iter().all(|v| !v.is_array() && !v.is_object()) =>
                {
                    for (index, value) in values.iter().enumerate() {
                        if index > 0 {
                            out.write_char('|')?;
                        }
                        choice(out, value)?;
                    }
                }
                _ if hint == "auto" => out.write_str("value")?,
                _ => out.write_str(hint)?,
            }
        }
        out.write_str(close)?;
    }
    Ok(())
}

fn choice(out: &mut Line, value: &Value) -> fmt::Result {
    let plain = |c: char| {
        !c.is_whitespace() && !c.is_control() && !help::is_layout(c) && !"|[]\"".contains(c)
    };
    match value.as_str() {
        Some(text) if !text.is_empty() && text.chars().all(plain) => out.write_str(text),
        _ => out.write_str(&visible(&value.to_string())),
    }
}

// Follow a few local references.
fn resolve<'a>(mut schema: &'a Value, root: &'a Value) -> &'a Value {
    for _ in 0..DEPTH_LIMIT {
        let Some(target) = schema["$ref"]
            .as_str()
            .filter(|pointer| pointer.len() <= POINTER_LIMIT)
            .and_then(|pointer| root.pointer(pointer.strip_prefix('#')?))
        else {
            break;
        };
        schema = target;
    }
    schema
}

// The values of an enum, also when it is offered as "this enum or null".
fn enum_values<'a>(schema: &'a Value, root: &'a Value) -> Option<&'a Vec<Value>> {
    let schema = resolve(schema, root);
    if let Some(values) = schema["enum"].as_array() {
        return Some(values);
    }
    let choices = schema["anyOf"]
        .as_array()
        .or_else(|| schema["oneOf"].as_array())?;
    let mut others = choices
        .iter()
        .map(|choice| resolve(choice, root))
        .filter(|choice| choice["type"] != "null");
    match (others.next(), others.next()) {
        (Some(only), None) => only["enum"].as_array(),
        _ => None,
    }
}

fn has_fields(schema: &Value) -> bool {
    schema["properties"]
        .as_object()
        .is_some_and(|fields| !fields.is_empty())
}

// Whether a field's value is worth showing beyond its name.
fn nests(schema: &Value, root: &Value, level: usize, depth: usize) -> bool {
    let schema = resolve(schema, root);
    depth < DEPTH_LIMIT
        && (level < OBJECT_LEVELS && has_fields(schema)
            || schema
                .get("items")
                .is_some_and(|items| nests(items, root, level, depth + 1)))
}

fn shape(out: &mut Line, schema: &Value, root: &Value, level: usize, depth: usize) -> fmt::Result {
    let schema = resolve(schema, root);
    if level < OBJECT_LEVELS && has_fields(schema) {
        out.write_char('{')?;
        for (index, (name, field)) in help::sorted_fields(&schema["properties"])
            .into_iter()
            .enumerate()
        {
            if index > 0 {
                out.write_str(", ")?;
            }
            out.write_str(&visible(name))?;
            if nests(field, root, level + 1, depth) {
                out.write_str(": ")?;
                shape(out, field, root, level + 1, depth + 1)?;
            }
        }
        out.write_char('}')
    } else if depth < DEPTH_LIMIT
        && let Some(items) = schema.get("items").filter(|items| items.is_object())
    {
        out.write_char('[')?;
        shape(out, items, root, level, depth + 1)?;
        out.write_char(']')
    } else {
        out.write_str(schema["type"].as_str().map_or("value", |kind| match kind {
            "array" => "array",
            "boolean" => "boolean",
            "integer" => "integer",
            "null" => "null",
            "number" => "number",
            "object" => "object",
            "string" => "string",
            _ => "value",
        }))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn signature_lists_required_options_first_and_two_result_levels() {
        let input = json!({"type":"object", "required":["id"], "properties":{
            "status":{"type":"string","enum":["pending","paid"]},
            "id":{"type":"integer"}
        }});
        let output = json!({"type":"object", "$defs":{"order":{"type":"object","properties":{
            "id":{}, "lines":{"type":"object","properties":{"sku":{}}}
        }}}, "properties":{
            "items":{"type":"array","items":{"$ref":"#/$defs/order"}},
            "total":{"type":"integer"}
        }});
        assert_eq!(
            signature(&input, Some(&output)),
            " --id integer [--status pending|paid] -> {items: [{id, lines}], total}"
        );
    }

    #[test]
    fn hostile_schemas_stay_on_one_bounded_line() {
        let input = json!({"type":"object", "properties":{
            "a\nb":{"enum":["x\ny"]}, "long":{"enum":["z".repeat(10_000)]}
        }});
        let text = signature(&input, None);
        assert!(!text.contains('\n'), "{text}");
        assert_eq!(text.chars().count(), SIGNATURE_LIMIT + 3);
        assert!(text.ends_with("..."));
        let cycle = json!({"type":"array", "items":{"$ref":"#"}});
        assert!(signature(&json!({"type":"object"}), Some(&cycle)).len() < 40);
    }

    fn options(properties: Value) -> String {
        signature(&json!({"type":"object", "properties":properties}), None)
    }

    fn result(output: Value) -> String {
        signature(&json!({"type":"object"}), Some(&output))
    }

    #[test]
    fn limit_is_exactly_400_characters_not_bytes() {
        // " [--" + name + " string]"
        let name = |length| "é".repeat(length);
        let string = || json!({"type":"string"});
        let full = options(json!({name(388): string()}));
        assert_eq!(full, format!(" [--{} string]", name(388)));
        assert_eq!(full.chars().count(), 400);
        let cut = options(json!({name(389): string()}));
        assert_eq!(cut, format!(" [--{} string...", name(389)));
        // The result shares the limit: " -> {" + name + "}"
        assert_eq!(
            result(json!({"properties":{name(394): {}}})),
            format!(" -> {{{}}}", name(394))
        );
        assert_eq!(
            result(json!({"properties":{name(395): {}}})),
            format!(" -> {{{}...", name(395))
        );
    }

    #[test]
    fn escape_codes_and_line_breaks_are_visible_everywhere() {
        let bad = "\u{1b}[2J\r\n\u{9b}1m\u{7}\u{0}";
        let input = json!({"type":"object", "required":[bad], "properties":{
            bad:{"type":"string"}, "e":{"enum":[bad]}, "t":{"type":bad}, "r":{"$ref":bad}
        }});
        let output = json!({"properties":{bad:{"properties":{bad:{"type":bad}}}}});
        let text = signature(&input, Some(&output));
        assert!(!text.contains(char::is_control), "{text:?}");
        assert_eq!(text.matches("\\u001b[2J").count(), 4, "{text}");
    }

    // Python's splitlines and many editors break lines here, and U+202E
    // makes a terminal show the rest of the line backwards.
    #[test]
    fn unicode_line_breaks_and_direction_overrides_are_visible() {
        let text = options(json!({
            "a\u{2028}tools/fake":{"type":"string"}, "b":{"enum":["\u{2029}x", "\u{202e}y"]}
        }));
        for c in ['\u{2028}', '\u{2029}', '\u{202e}'] {
            assert!(!text.contains(c), "{text:?}");
        }
    }

    #[test]
    fn names_that_are_not_options_are_marked_as_json() {
        let string = json!({"type":"string"});
        assert_eq!(
            options(json!({"a=b":string, "":string, "help":string})),
            " [:JSON] [a=b:JSON] [-- --help string]"
        );
        // Required, but declared nowhere and forbidden as an extra property.
        let input = json!({"type":"object", "required":["id"], "additionalProperties":false});
        assert_eq!(signature(&input, None), " id:JSON");
    }

    // Copied to a shell, a bare `--first name string` is three words.
    #[test]
    fn a_name_with_a_space_is_not_shown_as_a_bare_option() {
        let text = options(json!({"first name":{"type":"string"}}));
        assert!(!text.contains("--first name string"), "{text}");
    }

    #[test]
    fn enums_are_spelled_out_only_when_small_and_simple() {
        let cases = [
            (json!({"type":"string", "enum":[]}), "string"),
            (json!({"enum":[]}), "value"),
            (
                json!({"enum":[1, 2.5, true, null, ""]}),
                "1|2.5|true|null|\"\"",
            ),
            (
                json!({"enum":["in stock", "a|b", "[x]", "\"", "é"]}),
                r#""in stock"|"a|b"|"[x]"|"\""|é"#,
            ),
            (json!({"enum":["1","2","3","4","5","6"]}), "1|2|3|4|5|6"),
            (json!({"enum":["1","2","3","4","5","6","7"]}), "string"),
            (json!({"enum":[{"a":1}]}), "object"),
            (json!({"type":"string", "enum":"abc"}), "string"),
        ];
        for (schema, expected) in cases {
            let text = options(json!({"x":schema}));
            assert_eq!(text, format!(" [--x {expected}]"), "{schema}");
        }
    }

    // What FastMCP and pydantic send for `Literal["pending", "paid"] | None = None`.
    #[test]
    fn small_nullable_enum_is_spelled_out() {
        let text = options(json!({"status":{"default":null, "anyOf":[
            {"type":"string", "enum":["pending","paid"]}, {"type":"null"}
        ]}}));
        assert!(text.contains("pending|paid"), "{text}");
    }

    #[test]
    fn recursive_references_end() {
        let root = json!({"$ref":"#"});
        assert_eq!(signature(&root, Some(&root)), " JSON -> value");
        let tree = json!({"type":"object", "$defs":{
            "a":{"$ref":"#/$defs/b"}, "b":{"$ref":"#/$defs/a"},
            "node":{"properties":{"id":{}, "children":{"type":"array","items":{"$ref":"#/$defs/node"}}}}
        }, "required":["loop"], "properties":{
            "loop":{"$ref":"#/$defs/a"}, "node":{"$ref":"#/$defs/node"}, "gone":{"$ref":"#/nowhere"}
        }});
        let text = signature(&tree, Some(&tree));
        assert_eq!(
            text,
            " loop:JSON [gone:JSON] [node:JSON] -> {gone, loop, node: {children, id}}"
        );
    }

    #[test]
    fn deep_and_wide_schemas_stay_short_and_fast() {
        let mut objects = json!({"type":"string"});
        let mut arrays = objects.clone();
        for _ in 0..100 {
            objects = json!({"type":"object", "properties":{"next":objects}});
            arrays = json!({"type":"array", "items":arrays});
        }
        assert_eq!(result(objects), " -> {next: {next}}");
        let text = result(arrays);
        assert!(text.len() < 40, "{text}");
        assert_eq!(text.matches('[').count(), text.matches(']').count());

        let fields: serde_json::Map<_, _> = (0..100_000)
            .map(|n| (format!("f{n}"), json!({"$ref":"#"})))
            .collect();
        let wide = json!({"type":"object", "properties":fields});
        let start = std::time::Instant::now();
        let text = signature(&wide, Some(&wide));
        assert!(start.elapsed().as_secs() < 5);
        assert!(text.starts_with(" JSON -> {f0: {f0, f1, f10,"), "{text}");
        assert_eq!(text.chars().count(), SIGNATURE_LIMIT + 3);
    }

    #[test]
    fn output_without_fields_or_without_a_schema() {
        for (output, expected) in [
            (json!(null), ""),
            (json!({"type":"object"}), " -> object"),
            (json!({"type":"object", "properties":{}}), " -> object"),
            (
                json!({"type":"array", "items":{"type":"string"}}),
                " -> [string]",
            ),
            (json!({"type":["string","null"]}), " -> value"),
            (json!({"properties":[1], "items":3}), " -> value"),
            (json!(true), " -> value"),
            // Arrays do not count as a level, a third object does.
            (
                json!({"items":{"properties":{"a":{"items":{"properties":{"b":{"properties":{"c":{}}}}}}}}}),
                " -> [{a: [{b}]}]",
            ),
        ] {
            assert_eq!(result(output.clone()), expected, "{output}");
        }
    }

    #[test]
    fn missing_or_invalid_input_schema_asks_for_json() {
        for input in [
            json!(null),
            json!(true),
            json!([1]),
            json!("object"),
            json!({}),
            json!({"type":"object", "properties":"x", "required":"id"}),
            json!({"type":"object", "oneOf":[{"required":["a"]}]}),
        ] {
            assert_eq!(signature(&input, None), " JSON", "{input}");
        }
        let odd = json!({"type":"object", "required":[1, null, "id"], "properties":{"id":7}});
        assert_eq!(signature(&odd, None), " --id value");
    }
}
