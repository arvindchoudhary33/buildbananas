--- A task's design, log and diff, each in a read-only buffer beside your work.

local M = {}

local function fail(err)
  vim.notify(err.message, vim.log.levels.ERROR)
end

--- A fresh scratch buffer in a split on the right, named `name`.
local function open(name, filetype)
  local old = vim.fn.bufnr(name)
  if old ~= -1 then
    vim.api.nvim_buf_delete(old, { force = true })
  end
  local buf = vim.api.nvim_create_buf(false, true)
  vim.api.nvim_buf_set_name(buf, name)
  vim.bo[buf].filetype = filetype
  vim.bo[buf].bufhidden = "wipe"
  vim.cmd("botright vsplit")
  vim.api.nvim_win_set_buf(0, buf)
  vim.wo[0].wrap = true
  vim.wo[0].linebreak = true
  vim.keymap.set("n", "q", "<cmd>close<cr>", { buffer = buf, desc = "Close" })
  return buf
end

--- Replaces the buffer's text, staying at the end when the cursor was there.
local function set_text(buf, text)
  local win = vim.fn.bufwinid(buf)
  local following = win ~= -1 and vim.api.nvim_win_get_cursor(win)[1] == vim.api.nvim_buf_line_count(buf)
  vim.bo[buf].modifiable = true
  vim.api.nvim_buf_set_lines(buf, 0, -1, false, vim.split(text, "\n", { plain = true }))
  vim.bo[buf].modifiable = false
  if following and win ~= -1 then
    vim.api.nvim_win_set_cursor(win, { vim.api.nvim_buf_line_count(buf), 0 })
  end
end

local function call(bananad, method, project, issue, done)
  bananad:call(method, { project = project, task = issue.identifier }, function(err, result)
    if err then
      return fail(err)
    end
    done(result)
  end)
end

function M.design(bananad, project, issue)
  call(bananad, "task.comments", project, issue, function(comments)
    if #comments == 0 then
      return vim.notify(issue.identifier .. " has no comments yet")
    end
    local parts = {}
    for _, comment in ipairs(comments) do
      parts[#parts + 1] = ("## %s · %s\n\n%s"):format(comment.author, comment.created_at, comment.body)
    end
    local buf = open("buildbananas://design/" .. issue.identifier, "markdown")
    set_text(buf, table.concat(parts, "\n\n"))
  end)
end

function M.diff(bananad, project, issue)
  call(bananad, "task.diff", project, issue, function(diff)
    if diff == nil then
      return vim.notify(issue.identifier .. " has no worktree yet")
    elseif diff == "" then
      return vim.notify(issue.identifier .. " has no changes")
    end
    local buf = open("buildbananas://diff/" .. issue.identifier, "diff")
    set_text(buf, vim.trim(diff))
  end)
end

local POLL_MS = 1500

--- The job's run, read again every moment while the job is active.
function M.log(bananad, project, issue)
  local buf
  local timer = assert(vim.uv.new_timer())
  local function stop()
    if not timer:is_closing() then
      timer:stop()
      timer:close()
    end
  end
  local function refresh()
    call(bananad, "task.transcript", project, issue, function(run)
      if run == nil then
        stop()
        return vim.notify(issue.identifier .. " has no job yet")
      end
      if not buf then
        buf = open("buildbananas://log/" .. issue.identifier, "markdown")
        vim.api.nvim_create_autocmd("BufWipeout", { buffer = buf, once = true, callback = stop })
      elseif not vim.api.nvim_buf_is_valid(buf) then
        return stop()
      end
      set_text(buf, run.text)
      if not run.active then
        stop()
      end
    end)
  end
  refresh()
  timer:start(POLL_MS, POLL_MS, vim.schedule_wrap(refresh))
end

return M
