#include "ReturnSummary.h"

bool QunbitSummarize(const int32_t *values, size_t count, QunbitSummary *out) {
    if (!values || !out || count == 0 || count > 32) return false;
    QunbitSummary result = { (int32_t)count, values[0], values[0], 0, 0 };
    for (size_t i = 0; i < count; i++) {
        const int32_t value = values[i];
        if (value < -10000 || value > 10000) return false;
        if (value < result.minimum_bp) result.minimum_bp = value;
        if (value > result.maximum_bp) result.maximum_bp = value;
        result.sum_bp += value;
        result.positive += value > 0;
    }
    *out = result;
    return true;
}
