# Warehouse stock count

app: libreoffice-calc
instruction: Finish the stock count sheet. Bin B-04 (SKU-4410, Bubble mailer) was counted by hand and holds 243. Enter 243 as its counted quantity, work out its difference as counted minus system, and set its status. Then update the Total row and save the file as CSV under the same name.

## Background

A stock count compares what the system says is in each bin with what a person counted there. All items, bins and numbers are made up.

- **Difference** is counted quantity minus system quantity. It is negative when stock is missing.
- **Status** is `Matched` when the difference is 0, `Adjusted` when it is not, and `Open` until the bin has been counted.
- **Total** adds up each number column. Its status is the number of lines that are still open, such as `1 open`.

## Post-save checks

Close the file, open it again, and check that:

- SKU-4410 has a counted quantity of 243, a difference of -7 and the status `Adjusted`.
- The Total row shows 844, 836, -8 and `0 open`.
- The other five lines are the same as before and in the same order.
- There are no extra rows, columns or files.

## The planted mistake

`wrong_output.csv` has the difference the wrong way round: 7 instead of -7. The total then shows 6 instead of -8. It is an easy slip, because 250 minus 243 feels natural, and the count and the status look right. The sheet would then say that stock was found when it is really missing.
