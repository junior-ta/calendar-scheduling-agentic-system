# Class demo

Complete the root README's setup and put your BullsAI key in the root `.env`.
Open a terminal in this `demo/` folder, then run:

```powershell
..\.venv\Scripts\python.exe run_demo.py --reset-demo
..\.venv\Scripts\python.exe run_demo.py
```

The runner reads `request.txt` and calls the real BullsAI model. Review the
proposal and type `yes` to approve the booking and relocation.

Show the resulting log:

```powershell
..\.venv\Scripts\python.exe run_demo.py --show-log
```

Finish by showing ten passing deterministic checks:

```powershell
..\.venv\Scripts\python.exe -m pytest -v test_cases.py
```
