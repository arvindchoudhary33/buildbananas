--- bananad's socket: JSON-RPC 2.0, one message per line.
--- Callbacks run on the main loop, so they may call the Neovim API.

local uv = vim.uv

local NOT_RUNNING = "bananad is not running: install it once with `bananad install`"
local CLOSED = "bananad closed the connection"

---@class buildbananas.Error
---@field code integer?
---@field message string

---@class buildbananas.Client
---@field on_event fun(params: table)?
---@field on_close fun()?
---@field private pipe uv.uv_pipe_t?
---@field private buffer string
---@field private next_id integer
---@field private waiting table<integer, fun(err: buildbananas.Error?, result: any)>
local Client = {}
Client.__index = Client

local function socket_path()
  local runtime = uv.os_getenv("XDG_RUNTIME_DIR")
  if not runtime or runtime == "" then
    return nil, "XDG_RUNTIME_DIR is not set, so bananad has no socket"
  end
  return runtime .. "/buildbananas/bananad.sock"
end

---@param path string? the socket, by default bananad's own
---@return buildbananas.Client
local function new(path)
  return setmetatable({
    path = path,
    buffer = "",
    next_id = 1,
    waiting = {},
  }, Client)
end

function Client:connected()
  return self.pipe ~= nil and not self.pipe:is_closing()
end

--- Connects, starting bananad through systemd when it is not running.
---@param done fun(err: buildbananas.Error?)
function Client:connect(done)
  if self:connected() then
    return done(nil)
  end
  local path, problem = self.path, nil
  if not path then
    path, problem = socket_path()
  end
  if not path then
    return done({ message = problem })
  end
  local pipe = assert(uv.new_pipe(false))
  pipe:connect(path, function(err)
    if err then
      pipe:close()
      local refused = err:match("^ENOENT") or err:match("^ECONNREFUSED")
      vim.schedule(function()
        done({ message = refused and NOT_RUNNING or ("cannot connect to bananad: " .. err) })
      end)
      return
    end
    self.pipe = pipe
    self.buffer = ""
    pipe:read_start(function(read_err, chunk)
      if read_err or not chunk then
        self:lose()
      else
        self:take(chunk)
      end
    end)
    vim.schedule(function()
      done(nil)
    end)
  end)
end

---@private
function Client:take(chunk)
  self.buffer = self.buffer .. chunk
  while true do
    local newline = self.buffer:find("\n", 1, true)
    if not newline then
      return
    end
    local line = self.buffer:sub(1, newline - 1)
    self.buffer = self.buffer:sub(newline + 1)
    local ok, message = pcall(vim.json.decode, line, { luanil = { object = true, array = true } })
    if ok and type(message) == "table" then
      vim.schedule(function()
        self:dispatch(message)
      end)
    end
  end
end

---@private
function Client:dispatch(message)
  if message.method == "event" then
    if self.on_event and message.params then
      self.on_event(message.params)
    end
    return
  end
  local reply = self.waiting[message.id]
  if not reply then
    return
  end
  self.waiting[message.id] = nil
  if message.error then
    reply({ code = message.error.code, message = message.error.message })
  else
    reply(nil, message.result)
  end
end

--- The connection ended: every call still waiting fails, then `on_close` runs.
---@private
function Client:lose()
  local pipe = self.pipe
  self.pipe = nil
  if pipe and not pipe:is_closing() then
    pipe:close()
  end
  vim.schedule(function()
    local waiting = self.waiting
    self.waiting = {}
    for _, reply in pairs(waiting) do
      reply({ message = CLOSED })
    end
    if self.on_close then
      self.on_close()
    end
  end)
end

---@param method string
---@param params table?
---@param reply fun(err: buildbananas.Error?, result: any)
function Client:call(method, params, reply)
  if not self:connected() then
    return reply({ message = CLOSED })
  end
  local id = self.next_id
  self.next_id = id + 1
  self.waiting[id] = reply
  local line = vim.json.encode({
    jsonrpc = "2.0",
    method = method,
    params = params or vim.empty_dict(),
    id = id,
  }) .. "\n"
  self.pipe:write(line, function(err)
    if err then
      self:lose()
    end
  end)
end

function Client:close()
  if self.pipe and not self.pipe:is_closing() then
    self:lose()
  end
end

return { new = new, NOT_RUNNING = NOT_RUNNING }
