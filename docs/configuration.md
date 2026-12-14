---
type: reference
status: active
authority: normative
criticality: normal
review:
  status: unreviewed
---

# Configuration

## `codapact.yaml`

```yaml
version: 1
source:
  type: openapi              # openapi | graphql
  path: openapi.yaml         # local path (relative to this file) or https URL
  upstream: https://api.example.com/openapi.yaml   # optional; remote copy `codapact sync` tracks
  documents: []              # companion documents, e.g. GraphQL operations
  options: {strict: true}
  patch: []                  # optional; JSON Patch fixes to the contract (see below)
shape:                       # ordered transforms; the model is re-validated after each
  - group: {by: tag}
  - paginate: {operations: [list_pets], next: next_cursor, items: items}
surface: {flatten_body: true, trim_namespace: true}
cli:
  program: petstore           # optional; default: the Python distribution that ships the CLI
  env_prefix: PETSTORE        # optional; environment variable prefix (default: program)
  previous_programs: [pets]   # optional; earlier names whose logins and settings carry over
  auth_plugin: my_auth:provider   # optional; see Authentication
  auth: {sso: {client_id: petstore-cli, scopes: [read]}}
  skill: {description: "Manage pets ..."}   # optional; ship an agent skill (see Agent skill)
  slim: [self, links]         # optional; boilerplate keys --slim drops from results
readme:                      # optional; README of the Python package (see README)
  name: Petstore API
  docs: https://petstore.example.com/docs
  repository: acme/codapact-petstore
e2e:                         # optional; tests shipped with the generated CLI
  scenarios:
    - {name: list pets, run: [pets, list], expect: {not_empty: ["$"]}}
targets:
  - {name: python, output: out/python, options: {package: petstore}}
  - {name: python-cli, output: out/python}
  - {name: python-readme, output: .}   # the same README at the repository root
  - {name: typescript, output: out/ts, options: {package: petstore}}
  - {plugin: [python, my_plugin.py], output: out/custom}
```

Each output directory gets a `.codapact-manifest.json`: the SHA-256 of every generated file
(used to refuse overwriting edits), the `generator` (`codapact/<version>`), `source` (type,
location, upstream, and SHA-256 of the contract and each document), `config_sha256` of the
project file, and `generated_at` (UTC). The timestamp only changes when anything else in the
manifest changes, so regenerating identical output leaves every file untouched.

Targets that share an `output` directory share options. When `python-cli` shares the
`python` directory, the library's `pyproject.toml` gains the CLI script entry.

A generated file whose only change is CRLF line endings (Git's `core.autocrlf=true`, the
Windows default) counts as unmodified, so `codapact generate` still overwrites it.

### Fixing a contract (`patch:`)

Provider contracts have bugs no shaping step reaches: a query parameter declared as an
object, a response without a schema. `source.patch` (or `patch` on an entry of `sources:`) is
a list of [JSON Patch](https://www.rfc-editor.org/rfc/rfc6902) operations applied to the parsed
contract before translation, so the fix survives `codapact sync` replacing the pinned file:

```yaml
patch:
  - op: test      # fails loudly once upstream changes what the fix assumes
    path: /paths/~1board~1{boardId}~1sprint/get/parameters/3/name
    value: state
  - op: replace
    path: /paths/~1board~1{boardId}~1sprint/get/parameters/3/schema
    value: {type: string}
```

Operations are `add`, `remove`, `replace`, `move`, `copy`, and `test`. Paths are JSON Pointers
(`~1` is `/`, `~0` is `~`, `-` appends to a list). A failing operation stops generation and
names the source and the operation's index. Manifests record the contract as pinned, so
`sync --check` compares the unpatched bytes with upstream.

## Sources

| Source | Option | Default | Meaning |
| --- | --- | --- | --- |
| both | `strict` | `true` | Unsupported features are errors; when `false`, they degrade with a warning (an OpenAPI `operationId` used twice names the later operation after its method and path). For GraphQL, `false` also builds schemas that break spec rules (as GitHub's does) and lists the problems as warnings |
| `graphql` | `name` | `GraphQL API` | API name |
| `graphql` | `version` | empty | API version |
| `graphql` | `url` | none | Endpoint; becomes the default server |
| `graphql` | `auth` | none | `bearer`, `basic`, `{api_key: HEADER}`, or `{schemes: {NAME: SPEC}}` with any [auth spec](#auth-specs); required on every operation |
| `graphql` | `depth` | `1` | Object nesting synthesized in schema mode (0–8) |

`source.max_bytes` (next to `type` and `path`, not under `options`) caps each contract
document; the default is 64 MB. Remote contracts and generated clients honour
`HTTPS_PROXY`, `HTTP_PROXY`, and `NO_PROXY`. Proxy URLs must use `http://` without
credentials; HTTPS traffic is tunnelled with `CONNECT`. Certificates are verified against
the operating system's trust store (Windows certificate store, macOS keychain, the system
bundle on Linux), so TLS-inspecting corporate proxies whose root certificate is installed
there work without extra settings; `SSL_CERT_FILE` names a PEM bundle to use instead.
Redirects are never followed: a generated client reports a 3xx as an error that names
its `Location`.

YAML contracts are read with YAML 1.2 rules, as OpenAPI requires: `on`, `off`, `yes`,
`no`, `=`, `12:30` and dates stay strings, exactly as in the equivalent JSON.

Request bodies are sent as JSON when the contract offers it, else as
`multipart/form-data` or `application/x-www-form-urlencoded` (object fields become form
fields; binary fields become file parts; a bare binary body, or a list of files, is sent as
parts named `file`),
else as text or raw bytes. `*/*` sends raw bytes for a binary or schema-less body and JSON
otherwise; a `*/*` response is read the same way. Binary values are `bytes`, a `str`, or a path (`os.PathLike`) in libraries, and
`TEXT`, `@FILE` or `@-` (stdin) on the command line; a file is sent under its own name.

### Pinned contracts and `codapact sync`

Generating from a remote `path` always uses the remote's current version. To pin a local copy
instead and still notice when the provider changes it, set `source.path` to the local file
and `source.upstream` to its URL:

| Command | Effect | Exit code |
| --- | --- | --- |
| `codapact sync` | Replaces the local file with the upstream bytes when they differ | 0, or 1 on error |
| `codapact sync --check` | Reports drift without writing (for CI) | 0 current, 3 out of date, 1 error |
| `--from URL` | Overrides `source.upstream` for one run | |

A copy that differs only in line endings is current. A copy that parses to the same JSON or YAML
as upstream (formatting only) passes `--check` and is rewritten by `codapact sync`. Drift
reports `info.version` old and new plus changed line counts, e.g.
`out of date (version 1.88.0 -> 1.89.0, +120 -30 lines): openapi.yaml vs https://...`.
`source.documents` are not synced.

`--check` also reads each target's `.codapact-manifest.json` and reports output generated from an
older local contract (`generated output is behind openapi.yaml: gen/python`), also exit 3. A CI
step that warns but does not fail:

```yaml
- run: codapact sync --check || { [ $? -eq 3 ] && echo "::warning::contract is out of date"; }
```

GraphQL with `documents` generates one operation per document operation with exact result
types. Without documents, it generates one operation per root field. A `#` comment block
directly above a document operation becomes its description; variable defaults
(`$first: Int = 5`) become parameter defaults.

When the first shaping step is `select`, it also filters before translation: operations it
excludes are never read, so problems in them (unsupported media types, odd enums, invalid
parameters) cannot block generation, and problems in schemas only those operations use are
reported as one warning. Model errors in operations it removes are likewise one warning.
This is the way to generate part of a very large contract in strict mode.

### Several contracts (`sources:`)

One coda can cover several contracts of one product, such as Jira's platform, Agile and
Service Management APIs plus Confluence on the same Atlassian site. Use `sources:` (a list)
instead of `source:`:

```yaml
api: {name: Atlassian Cloud}           # optional: name, version, docs of the merged API
sources:
  - name: jira                         # lower kebab case; namespace and collision prefix
    type: openapi
    path: contracts/jira-platform.json
    upstream: https://dac-static.atlassian.com/cloud/jira/platform/swagger-v3.v3.json
    shape:                             # runs on this contract alone, before the merge
      - select: {include: ["/rest/api/3/*"]}
      - group: {by: tag}
  - name: confluence
    type: openapi
    path: contracts/confluence-v2.json
    shape:
      - server: {url: "https://your-site.atlassian.net", prefix: /wiki/api/v2}
      - group: {by: tag}
shape:                                 # runs on the merged model
  - auth: {schemes: {session: {custom: "Browser sign-in"}}, alternative: true}
```

Each source takes the keys `source:` takes plus `name`, `namespace` and `shape`. Each is
read, translated, validated and shaped on its own (a leading `select` still filters before
translation); then the models merge, the result is validated again, and the top-level
`shape` runs.

| Part | Merge rule |
| --- | --- |
| Operations | Move under a namespace named after the source (`jira.issues`), or `namespace:` (dotted for deeper, `""` for none) |
| Operation names | A name two sources share becomes `<source>_<name>` in each; commands drop that leading word again, since the namespace says it |
| Types | A name two sources define becomes `<Source><Name>` in each (`JiraUser`), references included |
| Auth schemes | United by name; one name must mean the same scheme in every source (an `auth:` step per source makes them alike) |
| Servers | The first source's; a source with other servers is a warning (shape each to the same site with `server:`) |
| Version | `jira 1001.0.0; confluence 2.0.0` unless `api.version` is set |

The manifest records each contract and its digest. `codapact sync` checks every source that
has an `upstream` and prints one line per source; `--from` needs a one-source project. The
README's API source section lists every contract.

## Custom protocols

APIs that are not plain REST or GraphQL (GWT-RPC, JSON-RPC, XML-RPC, positional form
posts, vendor RPC formats) are still described with OpenAPI, so types, parameters,
shaping, the library surface, and the CLI work as usual. An `x-codapact-protocol`
extension names the protocol that really carries each operation:

```yaml
openapi: 3.1.0
x-codapact-protocol: {name: gwt-rpc, service: com.example.AppService}  # default for every operation
paths:
  /days/{date}:                       # path and method only shape names and the CLI
    get:
      operationId: getDay
      x-codapact-protocol: {method: getDayInfo, signature: [java.lang.String]}
  /api/v3/targets:
    get:
      operationId: getTargets
      x-codapact-protocol: false      # an ordinary HTTP operation
```

| Level | Meaning |
| --- | --- |
| document, path item, operation | `false` (no custom protocol from here down), a protocol name, or a mapping; nearer levels override keys of outer ones |
| mapping | `name` is the protocol; every other key is a JSON option the handler reads from `binding.options` |

Such an operation gets a `CustomBinding(protocol, options)` next to its HTTP binding. The
custom binding is the one executed; the HTTP binding only names parameters and shapes
commands, and is never sent. Calling an operation whose protocol has no handler fails with
an error naming the protocol, rather than sending the placeholder request.

A handler is a factory `(Exchange) -> handler` whose `call(operation, binding, arguments)`
returns the decoded result. `arguments` are the validated, wire-encoded parameters keyed by
parameter name. `codapact.runtime.send_authorized(exchange, operation, request)` sends one
request through middleware, retries, dry runs, tracing and the operation's credentials
(authenticators run last and can refresh a session); `exchange.decode(value,
operation.result, "$result")` validates the result according to `response_validation`.

```python
from codapact.runtime import HttpRequest, send_authorized


class GwtRpc:
    def __init__(self, exchange):
        self.exchange = exchange

    def call(self, operation, binding, arguments):
        body = encode(binding.options, arguments)  # protocol-specific
        request = HttpRequest("POST", f"{self.exchange.base_url}/app", {}, body)
        response = send_authorized(self.exchange, operation, request)
        return self.exchange.decode(decode(response.body), operation.result, "$result")
```

Register handlers per client (`Client(protocols={"gwt-rpc": GwtRpc})`,
`RuntimeClient(protocols=…)`; values may also be `"module:attribute"` strings, imported on
first use), or bake them into a generated package with Python target options:

```yaml
targets:
  - name: python
    output: gen/python
    options:
      package: acme
      protocols: {gwt-rpc: "acme._gwt:GwtRpc"}     # default handlers of the generated Client
      include: {_gwt.py: handlers/gwt.py}            # hand-written files copied into the package
  - {name: python-cli, output: gen/python}
```

`include` maps a path inside the package to a file relative to `codapact.yaml` (files outside
the project directory are refused). Included files are written and tracked like generated
ones, so the hand-written source stays outside the generated tree and regeneration copies
it again. The same mechanism ships an [auth plugin](#credential-fields) with the CLI
(`cli.auth_plugin: acme._session:provider`). Targets without the `binding:custom`
capability (TypeScript) refuse such contracts before generating.

## Shaping transforms

| Transform | Config |
| --- | --- |
| `server` | `url` (replaces the default server, e.g. a `https://{your-domain}` template), `prefix` (a path such as `/wiki/api/v2` moved from the server URL into every operation path, so `--base-url` is the site) |
| `select` | `include`, `exclude`: lists of globs or `{name, path, tag, kind, namespace, read_only}` selectors. Names match in any spelling (`getIssue`, `get-issue` and `get_issue` are the same); a glob starting with `/` or a method (`GET /rest/api/3/issue/*`) matches the HTTP path |
| `rename` | `operations`, `types`, `fields` (`Type.field`), `params` (`op.param`), `patterns` (`[{match: regex, replace: template}]` over operation names; explicit `operations` entries win); wire names are kept |
| `group` | `by: tag` or `by: path`, and/or `operations: {glob: dotted.namespace}` |
| `paginate` | `operations`, `style: cursor` (`param`, `next`; when `next` holds a next-page link (an `http(s)` URL, or a path with a query such as `/pages?cursor=abc`), the Python runtime sends the link's `param` value as the cursor and stops when the link has none), `offset` (`param`, `limit_param`), or `page` (`param`, default `page`; `start`, default `1`), and `items` (`$` when the result itself is the list). Operations matched only by a pattern that lack the param or items are skipped with a warning; operations named exactly are errors |
| `defaults` | `params: {"op_glob.param": value}`; the param becomes optional and the runtime sends `value` when it is omitted |
| `headers` | `{SELECTOR: {Header-Name: value}}` (selectors as in `select`, e.g. `addAttachment` or `POST /rest/*`). Each header becomes an optional header param defaulting to the value, so it is always sent unless overridden (`--x-atlassian-token`); a header the contract declares just gets the default. For vendor headers contracts mention only in prose, such as Jira's `X-Atlassian-Token: no-check` |
| `auth` | `schemes: {name: SPEC}` ([auth specs](#auth-specs)), `operations` (default all), `optional` (send credentials when set, call anonymously otherwise), `alternative` (add the schemes as another way to sign in instead of replacing the declared ones; anonymous access stays last). Without `alternative`, schemes no operation uses afterwards are removed. For contracts that omit or under-declare `securitySchemes`; re-declaring an identical scheme is allowed |
| `prune` | none; removes unreachable types (also run by `select`) |

## Surface options

| Option | Default | Meaning |
| --- | --- | --- |
| `flatten_body` | `true` | Expose record body fields as individual method params |
| `flatten_wrapper` | `true` | A required body `{"account": {...}}` with one record field exposes that record's fields |
| `trim_namespace` | `true` | `pets.list_pets` becomes `pets.list`; a noun phrase ending in the namespace is dropped (`months.get_plan_months` → `months.list`); a plural/singular clash yields `update` and `update_many`; names that would still collide are kept |
| `conventional_names` | `true` | `get_<plural>` becomes `list_<plural>`; a trailing `by_id` is dropped (`get_pet_by_id` → `get_pet`) |

## Targets

| Target | Option | Default |
| --- | --- | --- |
| `python` | `package` | from API name |
| `python` | `distribution` | package with `-` |
| `python` | `version` | `0.1.0` |
| `typescript` | `package` | API name in kebab case |
| `typescript` | `version` | `0.1.0` |

`python-readme` takes no options: it writes only `README.md`, in the format below, for the
first `python` target, usually into the repository root (`output: .`).

## README

The `python` target writes `README.md` next to the package, and `python-readme` writes the
same text wherever it is pointed. Every generated README has one format, in this order:

| Section | Shown when | Content |
| --- | --- | --- |
| Title | always | The distribution name |
| Badges | `readme.repository` is set | CI status, PyPI version, Python versions, license, API version, generating Codapact version |
| Introduction | always | `readme.about`, else "Typed Python client and `PROGRAM` command-line tool for the [NAME](docs)" |
| API source | `readme.docs` or `source.upstream` is set | Link to the API, the pinned contract (linked on GitHub when hosted there) and its upstream, the contract's `info.version`, its SHA-256, and the Codapact version: the exact input the code was generated from |
| Run | a CLI is generated | `uvx` commands (from PyPI, or `--from` the package folder when not published); never `uv tool install` |
| Credentials | the API has auth schemes | Environment variables per scheme, `cli.auth.SCHEME.docs`, `auth login`, `doctor` |
| Use | always | `readme.examples`, `describe --brief`, library usage |
| Extra sections | `readme.sections` | Your own sections, verbatim |
| Development | always | `codapact sync --check` / `sync` (with an upstream), `generate`, offline and live tests, pinned to the generating Codapact version |

| `readme` key | Default | Meaning |
| --- | --- | --- |
| `name` | contract title | Product name of the API, e.g. `YNAB API` |
| `about` | generated sentence | Replaces the introduction, e.g. for a service without a published API |
| `docs` | none | Public API documentation URL. Leave it out, and `source.upstream`, when the service publishes no API: the README then has no API source section or API badge |
| `repository` | none | GitHub `owner/name` (or its URL); turns on badges and repository links |
| `ci_workflow` | `ci.yml` | Workflow file the CI badge shows |
| `pypi` | `true` with `repository`, else `false` | Whether the package is on PyPI: PyPI badges and `uvx DISTRIBUTION` instead of `uvx --from PATH` |
| `badges` | all | Subset and order of `ci`, `pypi`, `python`, `license`, `api`, `codapact` |
| `examples` | none | Command lines after the program name, shown under Use |
| `sections` | none | List of `{title, body}` (Markdown) added after Use |

## Generated CLI settings

Precedence: flag, then environment, then settings file.

| Setting | Flag | Environment | File key |
| --- | --- | --- | --- |
| Base URL | `--base-url` | `<PREFIX>_BASE_URL` | `base_url` |
| Timeout | `--timeout` | `<PREFIX>_TIMEOUT` | `timeout` |
| Private network | `--allow-private` | `<PREFIX>_ALLOW_PRIVATE` | `allow_private` |
| Response validation | `--response-validation strict\|warn\|off` | `<PREFIX>_RESPONSE_VALIDATION` | `response_validation` |
| Response size limit | none | `<PREFIX>_MAX_RESPONSE_BYTES` | `max_response_bytes` (default 100 MB) |
| Output format | `-o`/`--output json\|jsonl\|yaml\|table\|raw` | `<PREFIX>_OUTPUT` | `output` |
| JSON style | none | `<PREFIX>_JSON_STYLE=auto\|pretty\|compact` | `json_style` |
| Error format | `--error-format text\|json` | `<PREFIX>_ERROR_FORMAT` | `error_format` |
| Credentials | none | `<PREFIX>_<SCHEME>`; basic uses `_USERNAME`/`_PASSWORD`; full chain under [Authentication](#authentication) | `auth_plugin`; secrets are never read from the file |
| Option defaults | the option itself | none | `defaults: {plan_id: "…"}` (option names, `_` or `-`) |
| Saved-login profile | `--profile NAME` | `<PREFIX>_PROFILE` | `profile`; otherwise the default from `auth use` ([Profiles](#profiles)) |
| Read-only mode | `--read-only` | `<PREFIX>_READ_ONLY=1` | `read_only: true` |
| Slim results | `--slim` (when `cli.slim` lists keys) | `<PREFIX>_SLIM=1` | `slim: true` |

The settings file is `--config PATH` or `$XDG_CONFIG_HOME/<program>/config.json`.
`<PREFIX>` is `cli.env_prefix` when set (upper snake case, e.g. `ACME`), else the program
name in upper snake case (`cli.program: my-tool` gives `MY_TOOL`). `<program> --help` lists
the credential variables for the contract's auth schemes.

Global options work before or after the command: `--base-url`, `--timeout`, `--profile`, `--config`,
`-o/--output`, `--query PATH` (`data.items[].name`, `data.items[0]`; with `--all` the
result is the item list, so `[].name`; a path that matches nothing fails with exit 2 and lists the keys that exist), `--dry-run`, `-v/--verbose`, `--error-format`,
`--allow-private`, and `--response-validation`. Command help lists them in one line;
`<program> --help` describes each.
`table` renders a list of objects, unwrapping single-list envelopes such as `{"data": {"items": [...]}}`.
JSON is indented on a terminal and compact (no whitespace) when stdout is a pipe or file,
where an agent or script reads it; `<PREFIX>_JSON_STYLE=pretty` or `compact` fixes one style.
`jsonl` prints one JSON value per line, unwrapping the same envelopes as `table`, and streams
`--all` results page by page. Output to a pipe or file is UTF-8 on every platform.

### Program name

The command is named after the Python distribution that ships it (`distribution`, else
`package` with `-` for `_`), so `uvx acme-api --help` runs it with no `--from`. When no
Python target names one, it is the API's name. `cli.program` overrides both.
Codas this project publishes are named `codapact-<api>` everywhere; see
[Publishing codas](publishing-codas.md#naming).

Renaming a CLI moves its keyring entries and settings directory to the new name. List
the old names in `cli.previous_programs`: a saved login found only under an old name
moves to the new one the first time it is read, `auth logout` removes every copy, and
the settings file and profiles are read from the old directory until the new one
exists. Set `cli.env_prefix` too if the environment variables should keep their names.

### Conventions every generated CLI follows

| Need | How |
| --- | --- |
| Help | `-h`/`--help` on every level; bare `<program>` or `<program> GROUP` prints help (exit `0`). Command help has a usage line with positionals and required options, examples, and a global-options reminder. |
| Version | `-V`/`--version`: `poke 0.1.0 (PokéAPI 2.10.0; codapact 0.4.0)`; the installed distribution's version when it differs from the generated `version` option (so a release tool can bump packaging alone) |
| Discovery for agents | `<program> describe [COMMAND…]`: JSON with every command's arguments (type, required, positional, choices, repeated), `read_only`/`destructive`/`paginated`, `requires_one_of` option groups, environment variables, exit codes, `start` (the steps an agent follows: doctor, credentials, describe, dry run) and `auth` (per scheme: environment variables, `auth login` commands, `docs` on how to get the credential, and whether every command or only some need it). `describe --brief` keeps those plus names, summaries, and usage lines, so one call is enough to start; past 150 commands it lists groups (name, summary, command count) instead, and `describe GROUP --brief` lists a group. Agent skills for a coda point here instead of repeating it (see [Agent skills for codas](../extras/agent-plugin/README.md)). Naming one command adds the JSON Schema of each JSON-valued argument; `--schemas` adds that and the output JSON Schema to every command. Printed to a pipe, `describe` is compact JSON. `--help` names the members of each JSON argument, and examples include one option of each `requires_one_of` group (see [Discovery efficiency](discovery-efficiency/README.md)) |
| Diagnosis | `<program> doctor [--offline]`: version, settings file, base URL and its source, credentials (set or missing, never printed), proxy, connectivity (any HTTP answer counts, a redirect included), and one signed-in call per configured scheme proving the server accepts the credential (`login: <scheme>`: `ok` names the call and, when the response says, who signed in; see [CLI credential chain](#cli-credential-chain)). Missing credentials fail only when every command needs them. Table on a terminal, JSON otherwise; exit `0` ready, `3` credentials missing or rejected, `4` API unreachable, `1` any other failed check |
| Completion | `<program> completion bash\|zsh\|fish\|powershell` prints a script that asks the program for candidates |
| Null values | a nullable option `--NAME` whose value travels in a JSON body, as a GraphQL variable, or to a custom protocol also has `--clear-NAME`, which sends JSON `null` (to clear a field in an update); the two exclude each other and either satisfies a required option. Query, header, cookie, path, and form values cannot carry null, so they get no `--clear-NAME`, and neither do positional arguments or the parameter `--all` pages through. `--NAME null` is the string `"null"`; a JSON option takes `null` only where it is sent (a usage error elsewhere). `describe` marks arguments that take null `"nullable": true`, with their `clear_flag` |
| Preview | `--dry-run` prints the HTTP request (method, URL, headers, body) without sending it; credentials appear as `$VARIABLE` placeholders (optional credentials that are not set stay off the request), and destructive commands skip confirmation |
| Tracing | `-v`/`--verbose` logs each request line and response status, size, and time to stderr, masking credential values and every value the request sends for a `format: password` type (a capability key in the path, a list item, a deepObject field). In OpenAPI 3.1 the format may also sit next to a `$ref` (`{$ref: ..., format: password}`); OpenAPI 3.0 ignores keywords next to `$ref`, so write it inline there |
| Mistakes | unknown commands, choices, and options get "did you mean" hints; leftovers are reported by the command they were given to; API failures name the command typed (`pets get failed with HTTP 404`) |
| Machine-readable errors | `--error-format json` prints one `{"error": {"type", "message", "exit_code", "status", "hint", "details"}}` object on stderr; contract warnings become `{"warning": …}` lines |

| Credentials | `<program> auth login\|logout\|status\|token\|profiles\|use`; see [Authentication](#authentication) |
| Agent skill | `<program> skill show\|install --dir DIR` when `cli.skill` is set; see [Agent skill](#agent-skill) |

`describe`, `doctor`, `completion`, `skill`, and `auth` are skipped when the API has a top-level command
of the same name.

API parameters keep their own names even when a global option has the same name. On a
command whose parameter is `query` (or `config`, `output`, `profile`, and so on), `--query`
after the command name is that parameter; give the global option before the command name.
The command's `--help` says which flags it takes over, and its `describe` entry lists them
under `shadowed_globals` (for example `["--query"]`). Short forms (`-o`, `-v`) are never
API parameters, so they work in either position.

```sh
codapact-jira user-search find-users --query bob                         # API parameter
codapact-jira --query '[].displayName' user-search find-users --query bob # global, then API
```

Only flags that would otherwise break the command are renamed to `--arg-NAME`: `--help`
everywhere, `--all` and `--max-items` on paginated commands, `--yes` on destructive ones,
and a flag that would clash with another option's `--no-NAME` (boolean) form. A
`--clear-NAME` flag never renames anything: it is left out where a parameter or a
`cli.extensions` option already has that name.
`--version` only exists before the
command name, so a `version` parameter keeps `--version`.

`tests/integration/test_cli_conformance.py` checks these conventions for every example
contract (Petstore, Library, PokéAPI, YNAB, Countries), including a `--dry-run` of every
command built from its own `describe` entry.

Read-only mode refuses every command without the `read_only` trait (exit `2`, before any
request); `--dry-run` still shows what it would send. Use it to keep an agent from changing
data: personas only hide commands, they do not block them. It also refuses the local commands
that change saved state (`auth login`, `logout`, `renew`, `use` and `skill install`); `auth
status`, `auth profiles` and `skill show` keep working. Values are `1`/`true`/`yes`/`on`
or `0`/`false`/`no`/`off`; anything else is a usage error rather than a silent "off". An auth
scheme whose variable would be `<PREFIX>_READ_ONLY` or `<PREFIX>_SLIM` is a generation error.

`--slim` drops the keys listed in `cli.slim` from objects at any depth of the result (before
`--query` and `--pick`), for APIs whose responses repeat links, avatars, and icons.

`--allow-private` must be written in full: argparse would otherwise read `--all` before the
command name, or on a command without paging, as `--allow-private`. Both are usage errors.

Commands for HTTP `DELETE` operations, or operations named `delete_*`/`remove_*`/`destroy_*`/`purge_*`,
ask for confirmation on a terminal and require `--yes` otherwise.

Validation errors name the command-line option (`--amount: expected an integer`).

Required path parameters without a default are positional, in URL order
(`repos get OWNER REPO`); the `--owner` form still works.

Responses that break the contract (a `null` where the contract promises a string) print
a warning and the data by default (`warn`). `strict` fails with exit `1`; `off` skips
response checks. Generated libraries default to `strict` and raise
`ResponseValidationError`, whose `data` holds the response.

Exit codes: `0` success, `1` API error or contract break, `2` usage or validation, `3` auth
(missing credentials or HTTP 401/403), `4` transport, `130` interrupted. Root help and
`describe` list them.

### Agent skill

`cli.skill` makes the CLI ship an agent skill as package data, so the skill always matches
the installed version, and adds a `skill` command to install it:

```console
$ uvx codapact-acme skill install --dir ~/.agents/skills
{"skill": "codapact-acme", "path": "/home/me/.agents/skills/codapact-acme", "files": ["SKILL.md"], "status": "created"}
$ uvx codapact-acme skill show          # print SKILL.md
```

| `cli.skill` | Skill |
| --- | --- |
| `true` | The standard thin coda skill ([create-coda-skill](../extras/agent-plugin/skills/create-coda-skill/SKILL.md) template) with a generic description |
| `{description: TEXT, api_name: NAME}` | The same template with this description (decides when an agent loads the skill) and product name; both optional. `api_name` defaults to the contract title without a trailing `API` |
| `{path: FILE_OR_DIR}` | A hand-written `SKILL.md`, or a folder holding one plus other UTF-8 text files (no binary assets), relative to `codapact.yaml` and inside its directory; copied as is |

`skill install --dir DIR` writes `DIR/NAME/`, where `NAME` is the skill's front-matter
`name` (the program for the template), creating `DIR` if needed (`~` is expanded). It
records what it wrote in `NAME/.codapact-skill.json`, so rerunning it after an update
replaces an unmodified copy (`status: updated`, or `unchanged`), while a copy with local
edits, a file at one of its paths that it did not write, or a folder another program
created, is left alone unless `--force` is given. `--dry-run`
reports the status without writing. The generated README gains an "Agent skill" section.

### Personas

A large API buries everyday commands among admin and integration endpoints. `cli.personas`
defines curated views; each shows the commands for one kind of work:

```yaml
cli:
  default_persona: jira                # optional; without it every command shows
  personas:
    jira:
      description: Everyday issue work - issues, comments, JQL search, worklogs
      include:                         # select selectors: name glob, path, tag,
        - {namespace: jira.issues}     #   namespace, kind, read_only
        - {namespace: jira.projects, read_only: true}
      exclude: ["*_bulk_*"]
    agile: {description: Boards and sprints, include: [{namespace: "agile.*"}]}
```

Selectors are resolved at generation. A selector that matches nothing, a persona that shows
nothing, and the name `all` (reserved: every command) are configuration errors.

The generated CLI chooses personas from `--persona NAME[,NAME]`, then `<PREFIX>_PERSONA`,
then `"persona"` in the settings file, then `cli.default_persona`. Commands outside the
active personas are hidden from `--help`, `describe`, `describe --brief` and completion,
and group summaries count only what shows; they still run, and `describe COMMAND` still
describes one by name, so a persona trims what is shown without blocking anything. Root
help ends with `persona: jira (155 of 1005 commands shown)`. The `personas` command lists
each persona's description, command count and whether it is active; `describe` carries the
same data under `personas`, and its start steps tell agents to pick one.

## Authentication

Three layers, each usable without the next:

| Layer | What it is | Use it for |
| --- | --- | --- |
| Source | `AuthProvider.credential(scheme) -> Credential \| Authenticator \| None` | Where a secret comes from: environment, a command, the OS keyring, a vault |
| Built-in flow | `OAuth2(grant, store)` with `ClientCredentials`, `PasswordGrant`, `DeviceCode` (RFC 8628), `AuthorizationCodePKCE` (loopback redirect); refresh tokens; OIDC discovery | Standard OAuth 2.0 / OpenID Connect without code |
| Bespoke | `Authenticator.authenticate(request, scheme) -> request`, optional `refresh(scheme) -> bool` and `expired(response, scheme) -> bool` | Request signing (HMAC, AWS SigV4), token exchange, browser sign-in sessions, anything else |

An `Authenticator` runs last, after middleware, so a retried request is signed again. On
HTTP 401 the runtime calls `refresh()` and, if it returns true, sends the request once more.
Servers that reject a session some other way (a redirect to a sign-in page, an HTML login
form, a vendor error code) are recognised by `expired()`, which sees every response: when it
returns true the runtime refreshes and resends the same way, and if the session is still
rejected the call fails with `AuthError` (CLI exit code 3).

### Auth specs

Used by the `auth` transform, the GraphQL `auth` option, and `cli.auth`:

| Spec | Meaning |
| --- | --- |
| `bearer`, `basic` | `Authorization` header |
| `{api_key: NAME, in: header\|query\|cookie}` | key sent under `NAME` |
| `oauth2` | bearer token; flows come from settings or `auth login` |
| `{oauth2: {client_credentials\|authorization_code\|device_code\|password: {token_url, authorization_url, device_authorization_url, refresh_url, scopes}}}` | OAuth 2.0 with known endpoints |
| `{openid: DISCOVERY_URL}` | OAuth 2.0 whose endpoints come from `.well-known/openid-configuration` |
| `custom` or `{custom: DESCRIPTION}` | needs an `Authenticator` (plugin or library code) |

Every spec map also takes `docs` (for `custom` it replaces the description). OpenAPI `oauth2` (including 3.2 `deviceAuthorization`) and
`openIdConnect` map to the same model; other schemes (`mutualTLS`, `http` with an unknown
scheme) become `custom` with an info diagnostic.

### CLI credential chain

The first source that has a credential wins, per scheme:

1. Plugin: `<PREFIX>_AUTH_PLUGIN`, settings file `auth_plugin`, or `cli.auth_plugin`,
   as `module:function`. The function takes an `AuthContext` (`api`, `program`,
   `env_prefix`, `environ`, `store`, `http`) and returns an `AuthProvider` or a
   `{scheme: Credential | Authenticator | str}` map.
2. Environment: `<PREFIX>_<SCHEME>` (basic: `_USERNAME`, `_PASSWORD`).
3. Command: `<PREFIX>_<SCHEME>_COMMAND`, run without a shell; stdout is the secret
   (`op read …`, `vault kv get …`, `gh auth token`).
4. OAuth client: `<PREFIX>_<SCHEME>_CLIENT_ID` + `_CLIENT_SECRET` (optional `_SCOPES`)
   runs the client-credentials grant and caches the token.
5. Browser session, for schemes with `cli.auth.<scheme>.browser` (see
   [Browser sign-in](#browser-sign-in)).
6. Saved login from `<program> auth login`.

`cli.auth: {SCHEME: {client_id, scopes, flow, audience}}` bakes public OAuth settings into
the CLI (no secrets); `fields` declares [credential fields](#credential-fields); `docs` tells a
person how to get the credential (shown in `describe` under `auth`, e.g. "Create a personal
access token under Account Settings > Developer Settings"); `check` names a read-only operation
(a query; over HTTP, a `GET`) that needs no arguments and accepts the scheme on its own and never
anonymous callers (any spelling, `getCurrentUser`), which `doctor` calls to prove the credential works; `check: false` turns the call off. Without `check`, `doctor` picks a query
(over HTTP, a `GET`) that runs without arguments and accepts this scheme on its own, preferring one about
the signed-in identity (`/user`, `/me`, `/myself`, `viewer`, `.../current`), then the shortest
path. The call sends only that scheme's credential. A 401, 403, redirect or `expired()` fails
the `login: <scheme>` check with exit code 3 and says where to replace the credential;
any other error fails it as "not verified" (exit 4 when the API is unreachable, else 1).
The row names the caller (`as id ...`) only when the route returns the caller's own record.
A 403 or redirect from an operation doctor picked itself, or a token service error (HTTP 5xx),
fails as "not verified" (exit 1) with no repair hint; name a `check` every credential may
call. Details give the HTTP status only, never a redirect target.
The row's `fix` (printed in full under the table) says where to replace the credential: the
environment variable or command it came from, or `auth login` with `--scheme`/`--profile`.
`--dry-run` skips the call, and the credential chain is resolved once for the whole run. When
no operation qualifies, the row warns and asks for a `check`.
`auth login` picks a flow in this order: `--flow`, then client credentials when a secret is
set, then device code, then authorization code with PKCE.
`--with-token` reads a static token from stdin; `--username` saves basic credentials.
`auth status` shows each scheme's source; `auth token` prints what a command would send;
`doctor` reports the same, never printing secrets.

### Browser sign-in

For services where API tokens are disabled, a scheme can use cookies from a real browser
session instead. Declare a `custom` scheme as an alternative and give it `browser`
settings:

```yaml
shape:
  - auth: {schemes: {session: {custom: "Browser sign-in"}}, alternative: true}
cli:
  auth:
    session:
      browser:
        login_url: "{base_url}/"                 # page that ends signed in on the API host
        cookies: [tenant.session.token]          # names that prove the session
        headers: {X-Atlassian-Token: no-check}   # sent with every request (optional)
        domain: example.atlassian.net            # cookie host (default: login URL host)
        signin_hosts: ["id.example.com"]         # sign-in hosts a rejected session redirects to
        sign_in_attempts: 3                      # form submissions per renewal with a saved password
        password_entry: auto                     # person: never type the password (below)
        flow: []                                 # declared steps for SSO, portals, 2FA (below)
```

* `<program> auth login --scheme session` opens a browser window; the person signs in
  (SSO, MFA and all) and the CLI saves the domain's cookies in the credential store once
  every named cookie is present and the page is back on the API host (5 minute limit).
* Each request sends the cookies a browser would send to that URL (domain, path, Secure
  and expiry rules) and the configured headers. A session only goes to the origin that
  issued it; after changing `--base-url`, sign in again.
* A 401, or a redirect to a sign-in page, renews the session without a window from the
  same browser profile (identity providers keep their own longer login) and resends once.
  A sign-in page is a host in `signin_hosts`, or, when that is unset, an off-host URL
  that looks like one (`login`, `sso`, `saml`, `oauth`...); other redirects, such as a
  303 to a result, are never treated as expiry, so writes are not replayed.
  When renewal fails the command exits 3 and asks for `auth login` again.
* Playwright drives the browser: install the `browser` extra
  (`pip install codapact[browser]`, or ship `playwright` with the coda). It uses an
  installed Chrome, then Edge, then Playwright's Chromium; `<PREFIX>_BROWSER=chrome|msedge|chromium`
  picks one.
* Each scheme and profile has its own browser directory under
  `$XDG_STATE_HOME/<program>/browser/<profile>/<scheme>` (`%LOCALAPPDATA%` on Windows);
  `auth logout` removes it and reports when it cannot. With
  `<PREFIX>_CREDENTIAL_STORE=memory` the browser profile is temporary as well.

### Credential fields

When a scheme needs several values that belong together (a login URL, username, password and
cookie name for a browser sign-in; a key ID and secret for request signing; an API key plus a
tenant), declare them as fields and let an auth plugin use them:

```yaml
cli:
  auth_plugin: browser_cookie_auth:provider
  auth:
    portal:
      fields:
        login_url: {help: page that sets the cookie}
        username: {}
        password: {secret: true}
        cookie_domain: {optional: true}
```

| Piece | Behaviour |
| --- | --- |
| `auth login --scheme portal` | Prompts for each field (secret ones hidden, saved values offered as defaults) and saves them together; `--field NAME=VALUE` sets a non-secret field without prompting |
| Environment | `<PREFIX>_<SCHEME>_<FIELD>` (e.g. `ACME_PORTAL_PASSWORD`) wins over a saved value |
| Plugin | `context.fields("portal")` returns `{name: value}`; missing required fields raise an error naming the variables and `auth login`. `context.session_key("portal")` is a store key for what the plugin obtains (e.g. a session cookie) |
| `auth status` | Shows where each field comes from (`set (VAR)`, `saved`, `missing`), never the value |
| `auth logout` | Forgets the fields and the plugin's cached session |

The sign-in itself (multi-step forms, SSO, redirects, MFA) stays in the plugin; fields only
supply and store its inputs. Field names are lower snake case; `secret`, `optional` and `help`
are the only keys.

Saved credentials and tokens go to the OS keyring when one is usable, one entry per profile
and scheme named `codapact:<program>:<profile>:<scheme>` (user name `<profile>:<scheme>`; for
example `codapact:ynab:default:bearer` in Windows Credential Manager), otherwise to a
`0600` JSON file at `$XDG_CONFIG_HOME/<program>/credentials.json` (keys `<profile>:<scheme>`).
`<PREFIX>_CREDENTIAL_STORE=keyring|file|memory` forces one. Logins saved before profiles
existed (keyring service `<program>` before 0.6.1, `codapact:<program>:<scheme>` in 0.6.1)
belong to the `default` profile and move to its name the first time they are read.

Each saved login records the site (base URL) it was entered for, and a command for another
site does not use it, whichever store or settings file is in effect: changing `base_url`
in the settings file, or switching between the keyring and the file, never sends a saved
credential to a site it was not entered for. Sites compare without case in the scheme and
host and without a trailing `/`; a different path is a different site. A login saved while
no site was chosen (a placeholder server and no `--base-url`) is bound to the URL requests
actually went to. A site change asks before replacing logins saved for another site (by the
site each records) and forgets them only once the new login has worked. Logins saved before 0.14 have no site and are used as before until the next
`auth login`. A value too large for
one keyring entry (Windows allows 2,560 bytes, which browser session cookies exceed) is
split across entries `<key>#<generation>.<n>`; the previous value stays readable until the
new one is complete, old parts that cannot be removed stay listed until a later save or
`auth logout` removes them, and commands take `~/.cache/codapact/locks/<service>.lock` while
they read or write (without one if that folder cannot be written). The Windows backend keeps an overwritten value as `<user>@<service>`;
that copy is removed once the new value is written (so opting out of a saved password really
removes it). Logins written by earlier versions may have left such copies: `auth logout`
removes them.

### Profiles

Several saved logins per CLI: different accounts, or tokens with different access levels.

| Need | Command |
| --- | --- |
| First login | `auth login` saves to profile `default`, which becomes the default |
| Another login, named automatically | `auth login --new` (`profile-2`, `profile-3`, …) |
| Another login, named by you | `auth login --profile work` (creates `work`, or replaces its login) |
| List | `auth profiles`: name, whether it is the default, which schemes are saved, base URL, username |
| Change the default | `auth use work` |
| Use one for a single command | `--profile work` on any command, or `<PREFIX>_PROFILE=work` |
| Remove | `auth logout --profile work` (without `--scheme` it also forgets the profile) |

Selection order: `--profile`, `<PREFIX>_PROFILE`, the settings file's `profile`, the default
set by `auth use` (stored in `$XDG_CONFIG_HOME/<program>/profiles.json`, no secrets), then
`default`. Naming a profile that does not exist fails, except for `auth login`, which creates
it. `<PREFIX>_<SCHEME>` variables, credential commands and OAuth client settings still come
before a profile's saved login. `auth status` and `doctor` show the profile in use and the
exact keyring entry or file key a saved login came from.

Each profile also keeps non-secret settings in `profiles.json`: `base_url`, the `scheme` it
last signed in with, and per scheme the username (`username.<scheme>`). `auth login` saves
them, merging into the file as it is on disk so a login in another terminal is not lost. Commands read the base URL in this
order: `--base-url`, `<PREFIX>_BASE_URL`, the profile, the settings file, the contract
(`doctor` names the source, e.g. `profile work`).

#### `auth login` on a terminal

With stdin and stderr both terminals, `auth login` asks for what the command line leaves out:

1. **Base URL**, when the contract's server is a placeholder (`{site}`, `your-domain.…`),
   relative or missing and no URL is configured, or the profile already has one. `site.example` becomes `https://site.example`; a URL
   with a user name, password, query or fragment is refused, from the prompt, `--base-url`
   or `<PREFIX>_BASE_URL` alike. The default is the profile's URL, else the settings file's.
   Skipped when `--base-url` or `<PREFIX>_BASE_URL` is set. The site a login used is saved
   in the profile, so a later change to the settings file does not move it. Moving a profile with saved logins to another site asks first
   and forgets them (without a terminal it refuses): use `auth login --new` for a second
   site.
2. **Scheme**, from a numbered list showing each `cli.auth.<scheme>.docs` in full,
   wrapped to the terminal. Skipped with `--scheme` or when there is only one.
3. **The scheme's own prompts.** Basic asks for the username, then whether to save the
   password; a browser scheme asks for a username to fill in on the sign-in page (optional)
   and, when one is given, whether to save the password for renewal without a window.

Saved values are the defaults next time (`[shown in brackets]`; press Enter to keep). Without
a terminal, `auth login` behaves as before: `--scheme` is required when there are several.

#### Prompt labels

`cli.auth.<scheme>.labels` names what `auth login` asks for, so people type the right secret:
`labels: {username: Atlassian email, secret: API token}` makes the prompts `Atlassian email
(scheme "basic"):` and `API token (scheme "basic"):`. The defaults are `Username`, and
`Password` for basic schemes or `Token` for the others.

#### Keeping a password out of the keyring

On a terminal, a basic login asks whether to save the password, and the default answer is No
(it may be a directory or identity-provider password); `cli.auth.<scheme>.save_secret: true`
in `codapact.yaml` makes Yes the default, for schemes whose secret is an API token. Scripts
(no terminal, or `--with-token`) save it unless `save_secret: false`. `auth login
--no-save-secret` (or answering `n`) saves only the username for a basic scheme, replacing
any password saved before; the username belongs to that scheme alone. Later commands then take the password from
`<PREFIX>_<SCHEME>_PASSWORD` or, on a terminal, ask for it (hidden) the first time a request
needs it, and keep it in memory for that process only, exactly as typed. `auth token
--scheme NAME` asks too. Without a terminal or the variable the
command exits 3 and says so. `auth status` shows `saved username NAME (password asked when
needed)`. `auth logout --scheme NAME` forgets that scheme's username too. Declared `fields` are always
saved; `--save-secret` does not apply to them.

#### Browser schemes: what the sign-in window does

`auth login` opens a browser window and prints each step to stderr while it is open (not with
`--error-format json`). With a username, the window types it and submits it, then types and
submits the password too when you gave one (see below), with the same checks as a renewal.
Anything else is yours to finish in the window: a 2FA code (`waiting: a one-time-code (2FA)
page: enter the code in the window`), a CAPTCHA, a consent page, or a password you did not
give (`waiting: type the password in the window`). The window closes by itself once the
session cookies arrive, or after five minutes. The password is submitted once per sign-in:
if a password box comes back empty (a wrong password), the step says so, nothing is typed
again, and that password is not saved; type the right one in the window. A form that would
send the password to an untrusted or plain-HTTP page gets a warning instead.

#### Browser schemes: renewing without a window

By default a browser scheme stores no password: the identity provider's own session lives in
the per-profile browser directory, and an expired site session renews headlessly from it.
When that longer session has expired too, the next command fails until you run `auth login`
again. To renew even then, save the password: answer `y` when `auth login` asks
`Save the password so an expired session renews without a window?` (only asked when you gave
a username; the default is No unless `cli.auth.<scheme>.save_secret: true`), or pass
`--save-secret` (`--with-token` reads it from stdin). It is saved only after the sign-in
works, in the same store and bound to the same site as the session. A headless renewal then
types the username and password into each trusted sign-in page (the trust rule below) and
submits it: once per step of a page (a password box that appears after the username counts
as a second step) and at most three times per renewal (`browser.sign_in_attempts`, 1 to 10,
changes it for a coda whose sign-in has more steps), so MFA, a CAPTCHA or a wrong password
stop it and leave the next command to ask for `auth login`. The password's own form is the one
checked: it must submit to a trusted page (checked again after filling, in case the page
changed it), and a password is always posted, never put in a URL. Pages with a one-time-code
box, several password boxes or a new-password box, a form that names another account (even in
a hidden field), a disabled submit button, or an email-only form on a page that is not a
sign-in page (a `signin_hosts` host or a URL with sign-in words such as `login`) are left
alone. The browser itself blocks any request that would carry the password in a URL, by a method
other than `POST`, to a host that is not trusted, or through a `307`/`308` redirect off them,
whatever the page does on submit. A password is only typed into and sent to HTTPS pages (plain
HTTP only on `localhost`). It is kept exactly as typed (spaces too) inside the session record,
with the username and the sign-in pages (login URL, cookie domain, `signin_hosts`) it was
saved for; after a login with another username, or a change to those pages, it is not used
and `auth status` says so. Signing in as another username starts from a clean browser
profile, so the previous account's cookies are never saved as the new account's session.

If a renewal typed the password but got no session (a wrong password, a 2FA code page, a
CAPTCHA), the password is paused: later commands do not type it again (no lockout from
repeated attempts) until the next `auth login`, and `auth status` shows why. With 2FA, a
saved password only helps while the identity provider remembers the browser; otherwise the
code page stops the renewal and `auth login` opens a window for the code.

`<program> auth renew [--scheme NAME] [--fresh]` runs that renewal now and prints each step to stderr:
the pages visited (without their query), what was typed (never the values), and why it
stopped, for example `stopped: a one-time-code (2FA) page` or `waiting: this page was
already submitted (a wrong password stays here)`. It exits 3 when the renewal fails.
`--fresh` first empties the browser profile (cookies and site storage), as on a new device,
so the renewal runs the whole sign-in (password, then any 2FA page) instead of reusing the
identity provider's session; if it fails, run `auth login` to sign in again. `auth status` shows
`renewal: saved password, no window needed`; `auth login --no-save-secret`, answering `n`,
or `auth logout --scheme NAME` forgets it. Without a terminal or a flag, `auth login` leaves
a saved password as it is.

The scheme's saved username is typed into the first empty
username or email box of each sign-in page, never over what you typed, and only on trusted
pages: the login page's host, the cookie domain, and the scheme's `signin_hosts`, over
HTTPS (plain HTTP only for the login URL's own origin, for a local app). Nothing else is trusted, so for an external identity provider (Okta, Entra ID…) add
its host to `signin_hosts` to have the username filled there.

#### Declared sign-in steps (SSO hops, portals, prompts, waits, 2FA)

The built-in handling reads common username and password forms. For sign-ins it cannot read
on its own, declare the steps under `browser.flow`: an identity provider reached only after
the email (SSO), an internal portal that must be passed first, a question only the person can
answer, a page that verifies the browser for a few seconds, or a push, passkey or 2FA approval.

```yaml
browser:
  login_url: "{base_url}/"
  cookies: [session]
  signin_hosts: [portal.corp.example, login.microsoftonline.com, sso.corp.example]
  password_entry: person              # never type the password for the person (default: auto)
  flow:
    - page: "portal.corp.example/*"   # host and path glob (no scheme or query)
      do:
        - click: "text=Continue to the app"
    - page: login.microsoftonline.com
      when: "input[name=loginfmt]"    # only while this is visible
      do:
        - fill: {into: "input[name=loginfmt]", value: "{username}"}
        - click: "#idSIButton9"       # the page may now move to another host
    - page: login.microsoftonline.com
      when: "#idRichContext_DisplaySign"
      do:
        - person: {say: "Approve the sign-in on your phone",
                   until: {gone: "#idRichContext_DisplaySign"}}
          timeout: 120
    - page: "sso.corp.example/verify*"
      do:
        - ask: {prompt: "Badge number", into: "#badge"}
        - wait: 5                     # the page's own "verifying your browser" countdown
```

* A step runs on pages whose host and path match `page` (a host alone matches all its paths,
  `host/` only the root; the host is case-blind, the path is not) and that are trusted
  sign-in pages: list every portal and identity-provider host in
  `signin_hosts`. A step whose page is not trusted is skipped, and the trace says so.
* Each run of a step that clicks or presses a key counts toward `sign_in_attempts`, together
  with the built-in handling's submissions; raise it for a longer flow. The saved password
  is typed at most once per sign-in, by a step or by the built-in handling.
* A step runs once per page URL (`repeat: N`, at most 5, runs it again). It ends quietly when
  the page leaves `page` (a redirect to the identity provider after the email), so the next
  step picks the new page up. A page a step owns gets no built-in typing; other pages do.
* Actions (each one key, plus `optional: true` to go on when it fails and `timeout: SECONDS`,
  default 10 s, 300 s for `ask` and `person`, a `wait`'s own length; never past the
  sign-in's own limit):

| Action | Does |
| --- | --- |
| `goto: URL` | Opens a trusted URL (`{base_url}`, `{login_url}` and relative paths work) |
| `click: SELECTOR` | Clicks an element (Playwright selectors: CSS, `text=…`, …) |
| `fill: {into, value}` | Types a value; `{username}` and `{password}` are the saved ones, `{base_url}` too |
| `select: {into, value}` | Chooses an option |
| `press: {key, into}` | Presses a key (in an element, or the page) |
| `wait_for: {selector \| gone \| url}` | Waits until an element shows, goes away, or the URL matches a glob |
| `wait: SECONDS` | Lets the page's own checks finish (at most 60); ends early once signed in |
| `ask: {prompt, into, secret}` | Asks in the terminal (once per sign-in) and types the answer |
| `person: {say, until}` | Shows `say` and leaves the page to the person (2FA, push, passkey) until `until` holds (`selector`, `gone`, `url` or `cookie` on the page's own site; default: signed in) |

* `{password}` must be the whole value and goes only into a password box on an HTTPS trusted
  page whose form, if it has one, posts to one; a `secret: true` answer follows the same rule.
  The request guard checks what the browser really sends, as for the built-in handling.
* `ask` and `person` need the person, and so does `{password}` without a saved password: a
  renewal (no window) stops there (`stopped: flow NAME needs the person …`) and the command
  exits 3 asking for `auth login`. In the window, an action that fails hands the page to the
  person (`waiting: … finish in the window`) instead of ending the sign-in.
* `password_entry: person` keeps the password with the person: it is never typed, `auth login`
  does not offer to save it, and a saved one is forgotten. Renewal then relies on the identity
  provider still knowing the browser. Use it for sites that refuse automated password entry.
* Traces (`auth renew`, `auth login` steps) name each step and action, never a value typed.
* `<PREFIX>_SIGNIN_FLOW=path/to/flow.yaml` adds local steps for a company's own portal or
  identity provider without changing the coda: a YAML mapping with `flow` (run before the
  coda's steps), `signin_hosts` (added) and `password_entry` (can only turn `person` on).
* Auth plugins can add actions with `codapact.runtime.signin_flow.register_action` (for
  example a TOTP code from a secret store).

Libraries take the same objects directly:

```python
from codapact.runtime import ClientCredentials, OAuth2, StaticAuth

client = Client(
    auth=StaticAuth(
        {
            "token": "…",  # bearer / api key
            "sso": OAuth2(ClientCredentials(token_url, client_id, secret)),
            "signed": HmacSigner(key_id, secret),  # your Authenticator
        }
    )
)
```

The TypeScript client accepts a string, `{username, password}`, a token function, an
`Authenticator` object, or `clientCredentials({tokenUrl, clientId, clientSecret})`.

## Call hooks and CLI extensions

A call hook changes the arguments and results of operation calls; both methods are optional:

```python
class Markdown:
    def before(self, operation, arguments):  # before validation and encoding
        return arguments

    def after(self, operation, result):  # on the decoded result
        return result
```

`before` hooks run in order and `after` hooks in reverse; on paginated calls `after` runs
on each item (paging reads cursors from the unmodified page). Subclasses of `CallHook` and
`CliExtension` inherit pass-through defaults. Pass them as
`Client(hooks=[...])` or `RuntimeClient(hooks=[...])`, as objects, zero-argument factories,
or `"package.module:attribute"` strings.

`cli.extensions` lists `"package.module:factory"` strings (ship the module with the Python
target's `include`). Each factory receives the `CliRuntime` and returns an object with any of:

| Method | Purpose |
| --- | --- |
| `add_options(group, hidden)` | add global options; use `default=argparse.SUPPRESS`, and hide help when `hidden` |
| `hooks(args)` | call hooks for this invocation |
| `notes()` | lines added to `describe` notes so agents learn about the extension |

## Generated bundle tests

`python-cli` writes `tests/test_e2e.py` and `tests/e2e.json` into the bundle
(`options: {tests: false}` turns this off). Run them with `uv run pytest` in the bundle.

| Tier | Runs | Checks |
| --- | --- | --- |
| Offline | always | `--help` of every command; a `--dry-run` of every command with sampled arguments: method, path, and where each credential goes |
| Live | `<PREFIX>_E2E_LIVE=1` (or `CODAPACT_LIVE=1`) | `e2e.scenarios`, then a smoke call of each read-only command that needs no arguments |

A live case whose credentials are not configured is skipped;
`<PREFIX>_E2E_REQUIRE_AUTH=1` makes it fail instead.

Live cases are safe to run against someone else's account: smoke calls and scenarios run
with `--read-only`, so a command that changes data is refused before it is sent. A
scenario that must change data is marked `destructive: true`; it is skipped, with a
`DESTRUCTIVE` reason, unless `<PREFIX>_E2E_DESTRUCTIVE=1` is set. Set that only for a
disposable test account.

| `e2e` key | Meaning |
| --- | --- |
| `scenarios` | list of `{name, run, auth, expect, env, response_validation, stdin, destructive}`; `run` is the argument list after the program name |
| `scenarios[].destructive` | `true` for a scenario that changes data: skipped unless `<PREFIX>_E2E_DESTRUCTIVE=1`; others run with `--read-only` |
| `scenarios[].auth` | `any` (default), `required` (skip without credentials), `none` (run with every credential removed) |
| `scenarios[].expect` | `exit` (default `0`), `contains: {PATH: value}` (subset match), `not_empty: [PATH]`, `at_least: {PATH: n}`, `length_at_least: {PATH: n}`, `stderr_contains`; `PATH` uses the `--query` syntax, `$` is the whole result |
| `smoke` | `true` (default), `false`, or `{limit: 25, exclude: [glob]}` over command paths |
| `response_validation` | mode for every live case (default `strict`) |

## Generated names by target

| Target | Method params | Record fields |
| --- | --- | --- |
| Python | `snake_case` (keywords get a trailing `_`) | model names; the runtime codec maps them to wire names |
| TypeScript | `camelCase` | wire names; the bundled runtime sends values as typed, without a codec |

So `rename.fields` renames a Python `TypedDict` key but not a TypeScript type key. Method
parameters follow each language's convention in both targets.

## Formats

`format` values (`date`, `date-time`, `uuid`, …) are annotations, as in JSON Schema 2020-12:
the client does not reject values that do not match them, because real APIs accept extra
forms (YNAB's `month` path param is `format: date` but also takes `current`). CLIs show
`YYYY-MM-DD` / `DATETIME` as the option placeholder.
