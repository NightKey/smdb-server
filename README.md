# SMDB Web Server
An easy to use, not secured web server, because I don't like the other options, and I like to create my own solutions most of the time.

## Table of content
|              Section Name               |
|:---------------------------------------:|
|      [Requirements](#requirements)      |
|            [Usage](#usage)              |
|    [Server options](#server-options)    |
|       [Get handler](#get-handler)       |
|       [Put Handler](#put-handler)       |
|      [Post Handler](#post-handler)      |
|          [Websocket](#websocket)        |
|             [Data](#data)               |
|    [DirectoryWalker](#directorywalker)  |

## Requirements

 - Python 3.13 or newer (the server uses `warnings.deprecated`)
 - [websockets](https://pypi.org/project/websockets/) 17 or newer (the HTTP server hands the websocket connections over to the websockets 17 `Server` API)
 - `smdb_logger` (it is imported by the server, but passing a logger is optional)

## Usage

To start using this HTTP server, import the `Server` class and initialize it.

```python
from smdb_web_server import Server, UrlData

server = Server("127.0.0.1", 8080, title="Example server")
```

> The `HTMLServer` class is the original HTML only server. It still works, but it is deprecated and has the websocket support disabled. Use `Server` instead.

### Server options

| Parameter                   | Default         | Description                                                                                                                      |
|:----------------------------|:----------------|:---------------------------------------------------------------------------------------------------------------------------------|
| `host`                      | required        | Address to listen on.                                                                                                            |
| `port`                      | required        | Port to listen on.                                                                                                               |
| `root_path`                 | `"."`           | Folder that the relative paths in the [template and static dictionaries](#data) are resolved against.                            |
| `logger`                    | `None`          | An optional `smdb_logger` `Logger`.                                                                                              |
| `title`                     | `"HTML Server"` | Title used on the server's built-in pages (for example the 404 page).                                                            |
| `disable_cache`             | `False`         | Tell the browser not to cache any response.                                                                                      |
| `response_charset`          | `"UTF-8"`       | Encoding of the plaintext and JSON responses, and of the template files read from disk.                                          |
| `address_filter`            | accepts all     | A function that receives the client's IP address and returns `True` to accept it.                                                |
| `forward_exception_message` | `False`         | Send the message of unexpected exceptions (other than [KnownError](#knownerror)) to the client.                                  |
| `enable_websocket_server`   | `False`         | Enable the [websocket](#websocket) support. Needs `websocket_callback`.                                                          |
| `websocket_callback`        | `None`          | Function called with the messages of the websocket connections. See [Websocket](#websocket).                                     |

There is a possibility to send the exception messages (other than [KnownError](#knownerror)) by setting the `forward_exception_message` to true.

If the plaintext or JSON responses will use any specific encodings you can set the `response_charset` property when creating the `Server`. The default value is 'UTF-8'.

IP restrictions can be enforced by a function passed in to `address_filter`. The function receives the client's IP address as a string, and connections it rejects are closed without a response. For example, a local IP restriction could look like the following:

```python
from smdb_web_server import Server, UrlData


def restrict_ip_to_lan(ip: str) -> bool:
    return '.'.join(ip.split('.')[:-1]) == '192.168.0'


server = Server("127.0.0.1", 8080, title="Example server", address_filter=restrict_ip_to_lan)
```

`disable_cache` can be set to true to prevent the user's browser from caching the data sent.

An `smdb_logger` `Logger` can be passed in as `logger`, if desired, but it is not necessary.

### Adding handlers

To add a new url path, use the `add_url_rule` method.

```python
def index_handler(url_data: UrlData) -> str:
    ...

server.add_url_rule("/", index_handler)
```

`add_url_rule(rule, callback, protocol=None, disable_cache=False)` registers `callback` for requests to `rule`. The protocol of the requests it handles is, in this order:
 1. the `protocol` parameter, if it is given (`Protocol.Get`, `Protocol.Put` or `Protocol.Post`),
 2. the protocol the handler was decorated with (see below),
 3. otherwise `Protocol.Get`.

A handler can be decorated with the protocol it supports, so it doesn't have to be repeated when registering it:

```python
from smdb_web_server import Protocol

@Protocol.Post
def post_handler(url_data: UrlData) -> None:
    ...

server.add_url_rule("/post", post_handler)  # registered as a POST handler
```

`Protocol.Get`, `Protocol.Put` and `Protocol.Post` all work this way, and return the decorated function unchanged. An explicit `protocol` parameter wins over the decorator.

Handlers can be normal functions or `async` functions.

> Rules are stored globally, so every `Server` instance in the same process shares the same rules, templates and static files.

Url handlers can be assigned with a decorator as well:

```python
@server.as_url_rule("/help")
def help_handler(url_data: UrlData) -> str:
    ...
```

The decorator takes the same `rule`, `protocol` and `disable_cache` parameters as `add_url_rule`, and returns the decorated function unchanged. To combine them, put the `Protocol` decorator below it (`@Server.as_url_rule("/post")` above `@Protocol.Post`), because the rule is registered as soon as `as_url_rule` is applied. If `rule` is left out, the function's name is used as the rule exactly as it is, without a leading `/`.

To disable caching for one page, set the `disable_cache` flag to true when creating the handler:

```python
@server.as_url_rule("/help", disable_cache=True)
def help_handler(url_data: UrlData) -> str:
    ...
```

This will add headers to the response which tell the browser not to cache it.
To do this with the whole application, set the same flag to true, when instantiating the server.

All handlers can fail with a [KnownError](#knownerror) exception, which will result in a user controlled return code and reason. They can also fail with [NotFoundException](#notfoundexception), resulting in a standard 404 return value.

There is a catch-all for all handlers. Creating a rule with "*" as a rule will handle all incoming requests of that type that don't have a handler.

### Starting and stopping

To start the server, use either the `serve_forever` or the `serve_forever_threaded` function. Both take the [template dictionary](#template-dictionary) and the [static dictionary](#static-dictionary). The first will be a blocking call, the second will create a new thread, start it and return it. The name of the thread can be set with the optional `thread_name` parameter (default: `SMDB HTTP Server`).

```python
thread = server.serve_forever_threaded(template_dictionary, static_dictionary)
```

To stop the server, call `stop`. This ends the blocking call, or the thread created by `serve_forever_threaded`.

```python
server.stop()
```

`stop` shuts the server down in this order: if websockets are enabled, the messages that are still waiting are sent and the websocket connections are closed, and only then is the HTTP server closed. `stop` waits for the websockets to be closed, for at most 5 seconds. After that the HTTP server is closed anyway, which cuts off any client that has not answered the closing handshake by then. Call it from a thread other than the server's own, typically the main thread after `serve_forever_threaded`. Do not call it from a request handler, from `websocket_callback`, or from a signal handler while `serve_forever` blocks the same thread: all of those run on the server's event loop, which the shutdown needs.

## GET handler

This handler can return any string, but it's useful, if it returns an HTML file as string. This can be a hardcoded HTML code, or a static or dynamic file. For rendering HTML template files, the server has a helper function called `render_template_file`. This can render an HTML file from a pre-setup dictionary.

```python
def index_handler(url_data: UrlData) -> str:
    example_list = ["value1", "value2|False", "value3|True"]
    return server.render_template_file("index", page_title="Example Title", example_selector=example_list, button_1="Button 1 name", button_2="Button 2 name")
```

`render_template_file(name, **kwargs)` looks up `name` in the [template dictionary](#template-dictionary) (a trailing `.html` is ignored), then replaces the placeholders with the keyword arguments: a string replaces `{{ name }}`, and a list replaces `{{[ name ]}}`. Values of any other type are ignored, and their placeholders are left as they are.

If you need to just create a list to update an already rendered HTML page's selector, you can use `render_template_list`:

```python
def update(url_data: UrlData) -> str:
    return server.render_template_list("example_selector", ["value1|True", "value2|False", "value3|False"])

server.add_url_rule("/update", update)
```

This will result in the following list, if we use the `option` tag as shown in the [template dictionary](#template-dictionary) in the [data](#data) paragraph:

```HTML
<option disabled value></option>
<option value="value1" selected>value1</option>
<option value="value2">value2</option>
<option value="value3">value3</option>
```

The empty `<option disabled value></option>` is added at the top of every list built from a template that contains `option`. It is also marked `selected` if none of the values are.

## Put Handler

This handler can return a simple string or None. The incoming data will be the [UrlData](#urldata) of the request.
```python
from smdb_web_server import Protocol

def put_handler(url_data: UrlData) -> str:
    # Do stuff here.
    # Either return with string, or fail with KnownError
    ...

server.add_url_rule("/put", put_handler, Protocol.Put)
```

## Post Handler

This handler can return a simple string or None. The incoming data will be the [UrlData](#urldata) of the request.
```python
from smdb_web_server import Protocol

def post_handler(url_data: UrlData) -> str:
    # Do stuff here.
    # Either return with string, or fail with KnownError
    ...

server.add_url_rule("/post", post_handler, Protocol.Post)
```

## Websocket

When setting up the server, there is an option to start it with websocket support. This support is provided using the [websockets](https://pypi.org/project/websockets/) package.
For this `enable_websocket_server` needs to be true and `websocket_callback` needs to be a callable.

```python
from smdb_web_server import Server

def websocket_callback(uuid: str, message: str | bytes | None) -> None:
    pass

server = Server("127.0.0.1", 8080, title="Example server", enable_websocket_server=True, websocket_callback=websocket_callback)
```

Both settings are needed together:
 - If `enable_websocket_server` is true but there is no `websocket_callback`, websockets stay disabled and an error is logged.
 - If there is a `websocket_callback` but `enable_websocket_server` is false, the callback is ignored and a warning is logged.

When a connection tries to upgrade to a websocket connection, it will be handed over to websockets, and the messages will be handled through the server. Every connection gets its own `uuid`, which is passed to `websocket_callback` together with each incoming message. If websockets are disabled, the connection is closed with the reason "Websocket server is disabled". 

When a connection is closed, `websocket_callback` will be called with `None` as message. This also happens for every open connection when the server is stopped. When the server is stopped, the messages still waiting to be sent are sent first, then the connections are closed with the reason "Server closed", and only after that is the HTTP server closed (see [Starting and stopping](#starting-and-stopping)).

Sending to a connection is simple.

```python
server.send_websocket_message("uuid", "Message")
```

The message is added to a queue that belongs to that connection, and a background task sends the queued messages, in the order they were queued, about every tenth of a second. A few things to keep in mind:

 - If there is no connection with the given `uuid`, a warning is logged and the message is dropped.
 - Every connection can have up to 15 messages waiting to be sent. If its queue is full, `send_websocket_message` does not wait, it raises `queue.Full` (from the standard `queue` module). Catch it if you may send bursts of messages.
 - The messages still waiting when a connection closes are dropped.
 - `websocket_callback` is called on the server's event loop, so keep it short. It is fine to call `send_websocket_message` from inside it, as that never blocks.
 - The background task only runs when the server was started with `serve_forever` or `serve_forever_threaded`.
 - The websocket connections, their queues and the "finished" state that `stop` waits for are shared by every `Server` in the process, so run only one `Server` at a time.

## Data

### Template dictionary
 - Keys: The "file name" without extension
 - Value: The file's content, or a path in the following format: "PATH|{Relative path to file}". The path is relative to the server's `root_path`. Any value that starts with `PATH` is treated as a path.

This dictionary will be used to generate HTML response from the template. These templates can have replaceable values with the following format.
```HTML
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{{ page_title }}</title>
    <link rel="stylesheet" href="/static/style.css">
</head>
<body>
    <div class="container">
        <h2>Example Header</h2>
        <div class="grid-container">
                <label for="ExampleSelector">Example Selector:</label>
                <select id="ExampleSelector" class="fixed-width">
                    {{[ example_selector ]}}
                </select>
            <div class="button-group">
                <button id="ExampleButton1">{{ button_1 }}</button>
                <button id="ExampleButton2">{{ button_2 }}</button>
            </div>
        </div>
    </div>
    <script src="/static/script.js"></script>
</body>
</html>
```

In this page the `{{ page_title }}`, the `{{ button_1 }}` and the `{{ button_2 }}` will be replaced with one value, and the `{{[ example_selector ]}}` will be generated using a list.

The template dictionary should also contain a key-value pair, with the same name as the list placeholder, holding the repeatable value which fills the `{{[ example_selector ]}}` place.

```python
template_dictionary = {
    "index": "PATH|templates/index.html",
    "example_selector": """<option value="{{VALUE}}"{{SELECTED}}>{{VALUE}}</option>""",
}
```

Here, the `{{VALUE}}` will be replaced by the list's content, and the `{{SELECTED}}` will be replaced by either the value ` selected` or with an empty string, if the list's value is formatted in the following manner: `{value}|True`. If the value following the `|` character is not "True", it will be treated as if it was not present.

You can return a list by calling the `render_template_list` function by itself, or by rendering a full HTML page by calling `render_template_file`, with a list as an argument.

### Static dictionary
 - Keys: The "file name" without extension
 - Value: Either the file's content, or a path in the following format: "PATH|{Relative path to file}"

Static files will be sent automatically, if the correct URL is called. In the [Template Dictionary](#template-dictionary) example, the JavaScript and the CSS files are loaded from the path `/static/{file_name}`. This will result in the `{file_name}` file being served from the dictionary.

### KnownError

This error is used to send a user controlled response code to the requester. This exception can be used the following way:

```python
from smdb_web_server import KnownError
def fail(_):
    raise KnownError("Reason", 405)
```

### NotFoundException

This error can be used to return a standard 404 response.

```python
from smdb_web_server import NotFoundException
def not_found(_):
    raise NotFoundException()
```

### Protocol

This is a simple enum class to use with `add_url_rule` to determine the protocol to be used

Values: `Get`, `Put`, `Post`

### UrlData

This dataclass contains the following fields:

 - path: `String` object (The path of the URL, with its leading `/`, without the query and the fragment. For `/users?id=1#top` it is `/users`)
 - fragment: `String` object (Data following the `#` in the URL, an empty string if there is none)
 - query: `Dictionary` with string keys and values (Data following the `?` in the URL). The key will be the part following the `?` or `&` characters, and the value will be the part after the first `=` sign, so a value can contain `=` itself (`token=abc==` gives `abc==`). If there is no value, an empty string is used as a value in the dictionary.
 - data: `Bytes` object (Payload of the request, empty if the request has no body)
 - source_address: `String` object (source address of the request)
 - source_port: `Integer` (source port of the request)
 - headers: `Dictionary` with string keys and values (The request's headers)

## DirectoryWalker

This class can be used to build up the static and template files from the folders. It makes sure the paths can't get out of the originally set root path.

```python
from smdb_web_server import Server, DirectoryWalker

walker = DirectoryWalker("/srv/site")
template_dictionary = walker.load_path("/srv/site/templates")
static_dictionary = walker.load_path("/srv/site/static")

server = Server("127.0.0.1", 8080, root_path="/srv/site")
server.serve_forever_threaded(template_dictionary, static_dictionary)
```

`DirectoryWalker(root_path)` takes the root folder, which is turned into an absolute path. Nothing outside of it can be loaded.

`load_path(target_path)` walks through `target_path` and all of its subfolders, and returns a dictionary that can be used as a [template dictionary](#template-dictionary) or a [static dictionary](#static-dictionary):
 - Keys: The file's name, up to the first `.` (so `style.min.css` becomes `style`). Folders are not part of the key.
 - Values: `PATH|{path to the file}`, for example `PATH|/srv/site/templates/index.html`.

Files that end up with the same key overwrite each other, for example `app.js` and `app.css`, or two `index.html` files in different folders. Only one of them stays in the dictionary.

The paths in the values are built from the path passed to `load_path`, and the server joins them with its `root_path` when reading them. Use absolute paths, or paths relative to the server's `root_path`.

`load_path` fails in the following cases:
 - `FileNotFoundError`: `target_path` does not exist.
 - `Exception`: `target_path` is outside of the root path. Paths containing `..` are resolved first, so they can't be used to get out of it.

If `target_path` is a symbolic link, the place it points to has to be inside of the root path as well. Only `target_path` itself is checked: symbolic links found inside the folders that are walked are followed without any check, so don't keep links which point out of the root path in those folders.