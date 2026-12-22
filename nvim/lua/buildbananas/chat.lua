--- A task's chat in two buffers: the conversation above, read-only, and the message
--- you write below, sent with one key. bananad holds the chat, so the lines it
--- pushes are all that is shown here.

local M = {}

---@class buildbananas.Session
---@field bananad buildbananas.Client
---@field project string
---@field identifier string
---@field transcript integer
---@field input integer
---@field status string

---@type buildbananas.Session?
local session

local function last(buf)
  local n = vim.api.nvim_buf_line_count(buf)
  return n, vim.api.nvim_buf_get_lines(buf, n - 1, n, false)[1]
end

local function append(buf, text)
  local n, line = last(buf)
  vim.api.nvim_buf_set_text(buf, n - 1, #line, n - 1, #line, vim.split(text, "\n", { plain = true }))
end

--- Whole lines, always starting on a fresh line and leaving the next one empty, where
--- the reply streams in.
local function block(buf, lines, spaced)
  local n, line = last(buf)
  local previous = line
  if line == "" and n > 1 then
    previous = vim.api.nvim_buf_get_lines(buf, n - 2, n - 1, false)[1]
  end
  local text = table.concat(lines, "\n") .. "\n"
  if spaced and previous ~= "" then
    text = "\n" .. text
  end
  if line ~= "" then
    text = "\n" .. text
  end
  append(buf, text)
end

local function said(buf, text)
  local lines = vim.split(text, "\n", { plain = true })
  for i, line in ipairs(lines) do
    lines[i] = "> " .. line
  end
  lines[#lines + 1] = ""
  block(buf, lines, true)
end

local item = {
  said = function(buf, i)
    said(buf, i.text)
  end,
  text_chunk = function(buf, i)
    append(buf, i.text)
  end,
  tool_call = function(buf, i)
    block(buf, { ("  · %s%s"):format(i.name, i.summary and (" " .. i.summary) or "") })
  end,
  notice = function(buf, i)
    block(buf, { "-- " .. i.text }, true)
  end,
}

local function show_status(s)
  local win = vim.fn.bufwinid(s.transcript)
  if win ~= -1 then
    local title = ("%s  %s"):format(s.console and "console" or s.identifier, s.status):gsub("%%", "%%%%")
    vim.wo[win].winbar = " " .. title
  end
end

local function take_state(s, state)
  if state and state.status then
    s.status = state.status
    show_status(s)
  end
end

local function edit(s, fn)
  local buf = s.transcript
  local win = vim.fn.bufwinid(buf)
  local following = win == -1 or vim.api.nvim_win_get_cursor(win)[1] == vim.api.nvim_buf_line_count(buf)
  vim.bo[buf].modifiable = true
  fn(buf)
  vim.bo[buf].modifiable = false
  if following and win ~= -1 then
    vim.api.nvim_win_set_cursor(win, { vim.api.nvim_buf_line_count(buf), 0 })
  end
end

---@param s buildbananas.Session
local function apply(s, line)
  local kind = line.kind
  if kind == "cleared" then
    edit(s, function(buf)
      vim.api.nvim_buf_set_lines(buf, 0, -1, false, { "" })
    end)
  elseif kind == "history" then
    edit(s, function(buf)
      for _, i in ipairs(line.items) do
        if item[i.kind] then
          item[i.kind](buf, i)
        end
      end
    end)
  elseif item[kind] then
    edit(s, function(buf)
      item[kind](buf, line)
    end)
  elseif kind == "turn_ended" then
    local note = (line.error and ("error: " .. line.error)) or (line.stopped and "stopped")
    if note then
      edit(s, function(buf)
        block(buf, { "-- " .. note }, true)
      end)
    end
  elseif kind == "chat_closed" then
    edit(s, function(buf)
      block(buf, { "-- chat closed: " .. line.error }, true)
    end)
  elseif kind == "closed" then
    edit(s, function(buf)
      block(buf, { "-- chat closed" }, true)
    end)
  elseif kind == "unsent" and vim.api.nvim_buf_is_valid(s.input) then
    vim.api.nvim_buf_set_lines(s.input, 0, -1, false, vim.split(line.text, "\n", { plain = true }))
    vim.notify("Message not sent", vim.log.levels.WARN)
  end
end

--- Whether `chat`, a chat state from bananad, is the one this session shows.
local function shown(s, chat)
  if s.console then
    return chat.console
  end
  return chat.identifier == s.identifier
end

---@param params table an `event` notification
function M.on_event(params)
  if not session or params.type ~= "chat" or params.project ~= session.project then
    return
  end
  -- Lines of whatever chat bananad has open: not this one's when its chat was refused.
  if params.chat and not shown(session, params.chat) then
    return
  end
  if params.line then
    apply(session, params.line)
  end
  take_state(session, params.chat)
end

--- bananad refused the task's chat: only some tasks have one. Its design, log and
--- diff still open from here, so the buffers stay.
local function no_chat(s, err)
  s.status = "no chat"
  show_status(s)
  edit(s, function(buf)
    block(buf, { "-- " .. err.message }, true)
  end)
  vim.notify(err.message, vim.log.levels.WARN)
end

-- How bananad refuses a task whose stage has no chat; the console talks about any task.
local NO_STAGE_CHAT = "no stage chat"

--- Opens the console and starts a message about the task, to finish and send, as the
--- terminal UI does.
---@param snapshot table what `subscribe` returned, for a console that is open already
local function ask_console(s, snapshot)
  s.console = true
  show_status(s)
  if snapshot.chat.open and snapshot.chat.console then
    for _, line in ipairs(snapshot.transcript) do
      apply(s, line)
    end
    take_state(s, snapshot.chat)
  end
  s.bananad:call("chat.console", { project = s.project }, function(err, state)
    if session ~= s then
      return
    end
    if err then
      return no_chat(s, err)
    end
    take_state(s, state)
    local win = vim.fn.bufwinid(s.input)
    local empty = table.concat(vim.api.nvim_buf_get_lines(s.input, 0, -1, false), ""):match("^%s*$")
    if win ~= -1 and empty then
      local text = ("About %s: "):format(s.identifier)
      vim.api.nvim_buf_set_lines(s.input, 0, -1, false, { text })
      vim.api.nvim_set_current_win(win)
      vim.api.nvim_win_set_cursor(win, { 1, #text })
      vim.cmd("startinsert!")
    end
  end)
end

local function send(s)
  local text = table.concat(vim.api.nvim_buf_get_lines(s.input, 0, -1, false), "\n")
  if text:match("^%s*$") then
    return
  end
  vim.api.nvim_buf_set_lines(s.input, 0, -1, false, { "" })
  s.bananad:call("chat.send", { project = s.project, text = text }, function(err)
    if err then
      vim.notify(err.message, vim.log.levels.ERROR)
      if vim.api.nvim_buf_is_valid(s.input) then
        vim.api.nvim_buf_set_lines(s.input, 0, -1, false, vim.split(text, "\n", { plain = true }))
      end
    end
  end)
end

local function interrupt(s)
  s.bananad:call("chat.interrupt", { project = s.project }, function(err)
    if err then
      vim.notify(err.message, vim.log.levels.ERROR)
    end
  end)
end

function M.close()
  local s = session
  if not s then
    return
  end
  session = nil
  s.bananad:call("unsubscribe", { project = s.project }, function() end)
  for _, buf in ipairs({ s.transcript, s.input }) do
    if vim.api.nvim_buf_is_valid(buf) then
      vim.api.nvim_buf_delete(buf, { force = true })
    end
  end
end

local function scratch(name)
  local buf = vim.api.nvim_create_buf(false, true)
  vim.api.nvim_buf_set_name(buf, name)
  vim.bo[buf].filetype = "markdown"
  vim.bo[buf].bufhidden = "wipe"
  return buf
end

--- The current window, unless it holds a tool (the file tree, a picker) that would
--- push the chat's buffers out and wipe them: then the first window on a file, or a
--- new one.
local function editing_window()
  local current = vim.api.nvim_get_current_win()
  for _, win in ipairs({ current, unpack(vim.api.nvim_tabpage_list_wins(0)) }) do
    local ordinary = vim.api.nvim_win_get_config(win).relative == ""
      and vim.bo[vim.api.nvim_win_get_buf(win)].buftype == ""
    if ordinary then
      return win
    end
  end
  vim.cmd("botright new")
  return vim.api.nvim_get_current_win()
end

--- Opens the task's chat, or joins it when it is already the open one.
---@param bananad buildbananas.Client
---@param project string
---@param issue table
function M.open(bananad, project, issue)
  M.close()
  local s = {
    bananad = bananad,
    project = project,
    identifier = issue.identifier,
    transcript = scratch("buildbananas://chat/" .. issue.identifier),
    input = scratch("buildbananas://message/" .. issue.identifier),
    status = "opening",
  }
  session = s
  vim.bo[s.transcript].modifiable = false

  vim.api.nvim_set_current_win(editing_window())
  vim.api.nvim_win_set_buf(0, s.transcript)
  vim.wo[0].wrap = true
  vim.wo[0].linebreak = true
  show_status(s)
  vim.cmd("belowright 6split")
  vim.api.nvim_win_set_buf(0, s.input)
  vim.wo[0].wrap = true
  vim.wo[0].winfixheight = true

  local function map(mode, lhs, fn, buf, desc)
    vim.keymap.set(mode, lhs, fn, { buffer = buf, desc = desc })
  end
  map("n", "<CR>", function() send(s) end, s.input, "Send message")
  map({ "n", "i" }, "<C-s>", function() send(s) end, s.input, "Send message")
  map("n", "<C-c>", function() interrupt(s) end, s.input, "Interrupt the reply")
  map("n", "q", M.close, s.transcript, "Close chat")
  local views = require("buildbananas.view")
  for _, buf in ipairs({ s.transcript, s.input }) do
    for lhs, view in pairs({ ["<localleader>d"] = "design", ["<localleader>l"] = "log", ["<localleader>g"] = "diff" }) do
      map("n", lhs, function()
        views[view](bananad, project, issue)
      end, buf, "Task " .. view)
    end
  end
  vim.api.nvim_create_autocmd("BufWipeout", {
    buffer = s.transcript,
    once = true,
    callback = function()
      if session == s then
        vim.schedule(M.close)
      end
    end,
  })

  local function failed(err)
    vim.notify(err.message, vim.log.levels.ERROR)
    if session == s then
      M.close()
    end
  end

  bananad:call("subscribe", { project = project }, function(err, snapshot)
    if err then
      return failed(err)
    end
    if session ~= s then
      return
    end
    if snapshot.chat.open and snapshot.chat.identifier == issue.identifier then
      for _, line in ipairs(snapshot.transcript) do
        apply(s, line)
      end
      take_state(s, snapshot.chat)
    end
    bananad:call("chat.open", { project = project, task = issue.identifier }, function(open_err, state)
      if open_err then
        if session ~= s then
          return
        end
        if open_err.message:find(NO_STAGE_CHAT, 1, true) then
          return ask_console(s, snapshot)
        end
        return no_chat(s, open_err)
      end
      take_state(s, state)
    end)
  end)
end

return M
