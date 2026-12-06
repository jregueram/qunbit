#include "../Qunbit/ReturnSummary.h"
#include <assert.h>
#include <stdio.h>

int main(void) {
    int32_t values[] = {-10000, 0, 200, 10000};
    QunbitSummary out = {0};
    int32_t android_reference[] = {100, -99, 0, 5};
    assert(QunbitSummarize(android_reference, 4, &out));
    assert(out.count == 4 && out.minimum_bp == -99 && out.maximum_bp == 100 &&
           out.sum_bp == 6 && out.positive == 2);

    assert(QunbitSummarize(values, 4, &out));
    assert(out.count == 4 && out.minimum_bp == -10000 && out.maximum_bp == 10000 && out.sum_bp == 200 && out.positive == 2);
    assert(QunbitSummarize(values + 1, 1, &out) && out.positive == 0 && out.sum_bp == 0);
    int32_t full[32];
    for (size_t i = 0; i < 32; i++) full[i] = -10000;
    assert(QunbitSummarize(full, 32, &out) && out.sum_bp == -320000 && !out.positive);
    for (size_t i = 0; i < 32; i++) full[i] = 10000;
    assert(QunbitSummarize(full, 32, &out) && out.sum_bp == 320000 && out.positive == 32);
    full[31] = 10001;
    assert(!QunbitSummarize(full, 32, &out) && out.sum_bp == 320000);
    full[31] = -10001;
    assert(!QunbitSummarize(full, 32, &out));
    assert(!QunbitSummarize(full, 0, &out));
    assert(!QunbitSummarize(full, 33, &out));
    assert(!QunbitSummarize(NULL, 1, &out));
    assert(!QunbitSummarize(values, 1, NULL));
    puts("Qunbit return summary passed bounds, totals, signs and invalid inputs.");
    return 0;
}
