from textual.theme import Theme

# Colours from rose-pine/neovim lua/rose-pine/palette.lua, the main (dark) variant;
# roles follow rosepinetheme.com/palette.
ROSE_PINE = Theme(
    name="rose-pine",
    primary="#c4a7e7",
    secondary="#31748f",
    accent="#ebbcba",
    warning="#f6c177",
    error="#eb6f92",
    success="#9ccfd8",
    foreground="#e0def4",
    background="#191724",
    surface="#1f1d2e",
    panel="#26233a",
    dark=True,
    variables={
        "border": "#c4a7e7",
        "border-blurred": "#524f67",
        "text-muted": "#6e6a86",
        "text-normal": "#908caa",
        "block-cursor-foreground": "#e0def4",
        "input-selection-background": "#403d52",
    },
)
