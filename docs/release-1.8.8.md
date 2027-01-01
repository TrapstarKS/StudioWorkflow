# StudioWorkflow 1.8.8 for Windows, Linux and Mac

## Work in the open editor

StudioWorkflow can reuse a compatible Studio Edit session to inspect and change instances. Check the selected editor in `routes` before writing. If Studio loses a reply, check delivery history before repeating the operation. A write with an unknown outcome stays on its original route.

Use `clone_instance` with `confirm: true` to copy a subtree. Check `routes.operations.clone` first. The observer refuses trees that contain scripts. In Studio, script identities and editor text must be verifiable. See [editor selection and cloning](backends.md) and [compatibility with 1.8.7](compatibility.md).

## Initial sync and Play

On macOS, search checks indexed matches against the current files before returning them.

The bridge batches the initial script inventory. In three paired Linux runs with 3,000 disposable scripts, median initial inventory time fell from 4.70 to 2.97 seconds between the two implementation stages. This measurement excludes Studio and network time.

Native Play uses the updated KiuStudio engine. It releases cancelled task arguments earlier and adds support for `utf8.graphemes`. Use the matching Play executable. On macOS, simultaneous requests for the same asset now retry opening a newly created cache lock if the first open reports a missing file.

## Update

Update the host, plugin and managed skills together. Reload the plugin and restart MCP clients when saved work is safe. Wait for a fresh Edit inventory before checking capabilities. Rebuild the optional Rust core if you use it.

See [setup and rollback](setup.md) and [native packages](prebuilt.md). Apple Silicon support is experimental. No live Studio or Team Create session was used for release testing.
