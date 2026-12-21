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

--- A picker over the open tasks of the project in the current directory.
---@param on_choose fun(bananad: buildbananas.Client, project: string, issue: table)? what to do with the pick; by default, open its chat
function M.board(on_choose)
  on_choose = on_choose or require("buildbananas.chat").open
  connected(function(bananad)
    if not bananad then
      return
    end
    bananad:call("project.open", { path = vim.uv.cwd() }, function(err, snapshot)
      if err then
        return vim.notify(err.message, vim.log.levels.ERROR)
      end
      local open = vim.tbl_filter(function(issue)
        return not issue.closed
      end, snapshot.issues)
      if #open == 0 then
        return vim.notify("No open tasks in " .. snapshot.project)
      end
      vim.ui.select(open, { prompt = snapshot.project, format_item = label }, function(issue)
        if issue then
          on_choose(bananad, snapshot.project, issue)
        end
      end)
    end)
  end)
end

return M
