local M = {}

---@type buildbananas.Client?
local client

---@param done fun(client: buildbananas.Client?)
local function connected(done)
  if not client then
    client = require("buildbananas.client").new()
    client.on_event = require("buildbananas.chat").on_event
    client.on_close = function()
      client = nil
    end
  end
  client:connect(function(err)
    if err then
      vim.notify(err.message, vim.log.levels.ERROR)
      return done(nil)
    end
    done(client)
  end)
end

local function label(issue)
  return ("%s  %-6s  %-11s  %s"):format(issue.identifier, issue.stage, issue.status, issue.title)
end

--- Connects, opens the project in the current directory and hands both on.
---@param done fun(client: buildbananas.Client, snapshot: table)
local function in_project(done)
  connected(function(bananad)
    if not bananad then
      return
    end
    bananad:call("project.open", { path = vim.uv.cwd() }, function(err, snapshot)
      if err then
        return vim.notify(err.message, vim.log.levels.ERROR)
      end
      done(bananad, snapshot)
    end)
  end)
end

local CONSOLE = { console = true, identifier = "console", stage = "", status = "", title = "talk across every task" }

--- A picker over the console and the open tasks of the project in the current
--- directory; a pick opens its chat.
function M.board()
  in_project(function(bananad, snapshot)
    local open = vim.tbl_filter(function(issue)
      return not issue.closed
    end, snapshot.issues)
    table.insert(open, 1, CONSOLE)
    vim.ui.select(open, { prompt = snapshot.project, format_item = label }, function(issue)
      if not issue then
        return
      end
      if issue.console then
        require("buildbananas.chat").open_console(bananad, snapshot.project)
      else
        require("buildbananas.chat").open(bananad, snapshot.project, issue)
      end
    end)
  end)
end

--- The project's console: the chat across every task.
function M.console()
  in_project(function(bananad, snapshot)
    require("buildbananas.chat").open_console(bananad, snapshot.project)
  end)
end

--- A fresh console that talks an idea through before creating a task; asks for the
--- idea unless it is given.
---@param idea string?
function M.clarify(idea)
  local function start(text)
    if not text or text:match("^%s*$") then
      return
    end
    in_project(function(bananad, snapshot)
      require("buildbananas.chat").open_console(bananad, snapshot.project, text)
    end)
  end
  if idea and idea ~= "" then
    return start(idea)
  end
  vim.ui.input({ prompt = "Idea for a new task: " }, start)
end

return M
