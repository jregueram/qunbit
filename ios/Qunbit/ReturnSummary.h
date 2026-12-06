#ifndef QUNBIT_RETURN_SUMMARY_H
#define QUNBIT_RETURN_SUMMARY_H
#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>

typedef struct {
    int32_t count, minimum_bp, maximum_bp, sum_bp, positive;
} QunbitSummary;

bool QunbitSummarize(const int32_t *values, size_t count, QunbitSummary *out);
#endif
