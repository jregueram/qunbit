#ifndef QUNBIT_RETURN_SUMMARY_H
#define QUNBIT_RETURN_SUMMARY_H
#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>

typedef struct {
    int32_t count, minimum_bp, maximum_bp, sum_bp, positive;
} QunbitSummary;

bool QunbitSummarize(const int32_t *values, size_t count, QunbitSummary *out);

/* Native model runner: zero means an actual constrained inference succeeded. */
int QunbitDirection(const char *path, const char *prompt, double seconds, int32_t batch_threads, char *output, size_t output_size, int32_t *input_tokens);

#endif
