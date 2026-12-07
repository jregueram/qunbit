/* Native, bounded CPU inference using the same pinned llama.cpp and GGUF as Android. */
#include "ReturnSummary.h"
#include <llama/llama.h>
#include <pthread.h>
#include <string.h>
#include <time.h>
#include <stdbool.h>
#include <math.h>

static pthread_once_t backend_once = PTHREAD_ONCE_INIT;
static void init_backend(void) { llama_backend_init(); }
static double monotonic(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (double)t.tv_sec + (double)t.tv_nsec / 1e9;
}
static bool abort_at(void *value) { return monotonic() >= *(double *)value; }
static bool load_progress(float progress, void *value) { (void)progress; return !abort_at(value); }

int QunbitDirection(const char *path, const char *prompt, double seconds,
                    int32_t batch_threads, char *output, size_t output_size, int32_t *input_tokens) {
    if (!path || !prompt || !output || output_size < 8 || !input_tokens ||
        !isfinite(seconds) || seconds <= 0 || seconds > 80 || strlen(prompt) > 5000) return 1;
    output[0] = 0; *input_tokens = 0;
    double deadline = monotonic() + seconds;
    pthread_once(&backend_once, init_backend);
    int status = 2;
    struct llama_context *ctx = NULL;
    struct llama_sampler *sampler = NULL;
    struct llama_model_params mp = llama_model_default_params();
    mp.n_gpu_layers = 0;
    mp.progress_callback = load_progress;
    mp.progress_callback_user_data = &deadline;
    struct llama_model *model = llama_model_load_from_file(path, mp);
    if (!model) return 2;
    const struct llama_vocab *vocab = llama_model_get_vocab(model);
    llama_token tokens[2048];
    int32_t count = llama_tokenize(vocab, prompt, (int32_t)strlen(prompt), tokens, 1976, true, true);
    if (count < 1 || count > 1976) { status = 3; goto done; }
    *input_tokens = count;
    struct llama_context_params cp = llama_context_default_params();
    cp.n_ctx = 2048; cp.n_batch = 2048; cp.n_ubatch = 512;
    cp.n_threads = 2; cp.n_threads_batch = batch_threads < 2 ? 2 : batch_threads > 6 ? 6 : batch_threads;
    cp.offload_kqv = false; cp.op_offload = false;
    cp.abort_callback = abort_at; cp.abort_callback_data = &deadline;
    ctx = llama_init_from_model(model, cp);
    if (!ctx || abort_at(&deadline)) goto done;
    sampler = llama_sampler_chain_init(llama_sampler_chain_default_params());
    if (!sampler) goto done;
    struct llama_sampler *grammar = llama_sampler_init_grammar(vocab, "root ::= \"UP\" | \"FLAT\" | \"DOWN\"", "root");
    if (!grammar) goto done;
    llama_sampler_chain_add(sampler, grammar);
    llama_sampler_chain_add(sampler, llama_sampler_init_greedy());
    if (llama_decode(ctx, llama_batch_get_one(tokens, count)) != 0) goto done;
    size_t written = 0;
    for (int i = 0; i < 8; ++i) {
        if (abort_at(&deadline)) goto done;
        llama_token token = llama_sampler_sample(sampler, ctx, -1);
        if (llama_vocab_is_eog(vocab, token)) {
            if (!strcmp(output,"UP") || !strcmp(output,"FLAT") || !strcmp(output,"DOWN")) status = 0;
            break;
        }
        char piece[128];
        int32_t n = llama_token_to_piece(vocab, token, piece, sizeof(piece), 0, false);
        if (n <= 0 || (size_t)n >= output_size - written) goto done;
        memcpy(output + written, piece, (size_t)n);
        written += (size_t)n; output[written] = 0;
        if (!strcmp(output,"UP") || !strcmp(output,"FLAT") || !strcmp(output,"DOWN")) { status = 0; break; }
        if (llama_decode(ctx, llama_batch_get_one(&token, 1)) != 0) goto done;
    }
done:
    if (sampler) llama_sampler_free(sampler);
    if (ctx) llama_free(ctx);
    llama_model_free(model);
    if (abort_at(&deadline)) status = 4;
    if (status) output[0] = 0;
    return status;
}
