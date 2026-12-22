# Metals Investment Assistant

An AI agent that tracks a gold, silver and Indian-equity portfolio from live prices. You ask in plain English ("how am I doing?", "what if silver hits 200?"), Claude picks the right tools, and Python does the maths.

![Dashboard with sample data](docs/dashboard.png)

*All holdings and prices shown here are made up.*

## Try it in a minute

No API keys needed:

```bash
pip install -r requirements.txt
python metals_agent.py --demo
```

This values a sample portfolio and opens a dashboard in your browser.

## What it does

- **Values physical metal realistically.** It uses the price a dealer would pay you, not the higher price you'd pay to buy.
- **Estimates Indian prices.** It converts international prices to rupees per gram, then calibrates to the local rate you enter.
- **Follows a gold/silver ratio plan.** It tells you once when each level is hit, with the grams to swap and the estimated tax.
- **Runs what-if scenarios.** ETFs move with their metal, and other shares stay where they are.
- **Checks YouTube coverage.** It asks for the bull and bear cases separately, from a mix of channels.
- **Builds a dashboard** with charts of holdings, allocation, the ratio and break-even prices.

## How it works

```
You → Claude → picks from 12 Python tools → Yahoo Finance / YouTube → Claude explains the result
```

The tools do the calculations, and Claude only sees their results. YouTube channel IDs are cached, so each channel costs 2 API units instead of the 100 or more a search would use.

## Use your own portfolio

1. Copy `.env.example` to `.env` and add your keys. The YouTube key is optional.
2. Copy `portfolio.example.json` to `portfolio.json` and enter your holdings.
3. Run `python metals_agent.py`.

Both files are in `.gitignore`, so they stay on your computer. Your holdings are sent to the Claude API when you chat with the agent.

| Command | What it does |
|---|---|
| `full` | Complete update on every holding |
| `charts` | Builds and opens the dashboard |
| `set prices gold 10000 silver 130` | Sets today's local rates in ₹ per gram |
| `remember <note>` | Saves a note for later sessions |
| `quit` | Saves and exits |

## Tests

```bash
pip install pytest
python -m pytest
```

## Limits

- Yahoo Finance prices come from an unofficial source and can be delayed.
- Local prices are estimates until you enter a real rate.
- The tax figure is a flat-rate estimate.
- This is a personal project, not financial advice.

## Credits

Built by Rehaan Kapur, with Claude's help on the code.
