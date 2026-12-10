$$
V=\begin{cases} c\,\log_{10}(a\rho+b)+d & \rho\ge \mathrm{cut}_1\\ e\,\rho+f & \rho<\mathrm{cut}_1\end{cases}
$$

| a | b | c | d | e | f | cut₁ | 
|---|---|---|---|---|---|---|
| 1.0 | 0.01 | 0.2556207234 | 0.4105571848 | 6.6219437118 | 0.09286412512 | 0.01125000 |

in = reflection
reflection = IRE * 0.9
out 0.0 - 1.0
if you need 10bit code for “out”
.
10bit code = Round(out * 1023.0)


$$
\rho=\begin{cases} c \cdot 10^{(aV+b}+d & V\ge \mathrm{cut}_2\\ eV+f & V<\mathrm{cut}_2\end{cases}
$$

| z | y | x | w | v | u | cut₁ | 
|---|---|---|---|---|---|---|
| 1.0 | 0.01 | 0.2556207234 | 0.4105571848 | 6.6219437118 | 0.09286412512 | 0.01125000 |
