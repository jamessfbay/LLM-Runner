// One metadata line followed by one raw A-F logits object per input line.
#include <gguf.h>
#include <llama.h>

#include <array>
#include <cmath>
#include <iomanip>
#include <iostream>
#include <memory>
#include <stdexcept>
#include <string>
#include <vector>

static void require(bool ok, const char *message) {
    if (!ok) throw std::runtime_error(message);
}

static int model_width(const char *path) {
    std::unique_ptr<gguf_context, decltype(&gguf_free)> file(
        gguf_init_from_file(path, {true, nullptr}), gguf_free);
    require(bool(file), "cannot read GGUF");
    auto *g = file.get();
    auto arch = gguf_find_key(g, "general.architecture");
    require(arch >= 0 && gguf_get_kv_type(g, arch) == GGUF_TYPE_STRING &&
            std::string(gguf_get_val_str(g, arch)) == "qwen3", "expected Qwen3");
    auto emb = gguf_find_tensor(g, "token_embd.weight");
    require(emb >= 0 && gguf_get_tensor_type(g, emb) == GGML_TYPE_Q8_0,
            "expected Q8_0 token embeddings");
    auto width = gguf_get_tensor_ne(g, emb)[0];
    require(width == 2048 || width == 2560, "unsupported Qwen3 width");
    return static_cast<int>(width);
}

int main(int argc, char **argv) try {
    require(argc == 2, "usage: qwen_logits MODEL.gguf");
    llama_log_set([](ggml_log_level level, const char *s, void *) {
        if (level == GGML_LOG_LEVEL_ERROR) std::cerr << s;
    }, nullptr);
    llama_backend_init();
    const int width = model_width(argv[1]);
    auto mp = llama_model_default_params();
    ggml_backend_dev_t devices[] = {nullptr};
    mp.devices = devices;
    mp.n_gpu_layers = 0;
    auto *model = llama_model_load_from_file(argv[1], mp);
    require(model && llama_model_n_embd(model) == width, "model load or width mismatch");
    auto cp = llama_context_default_params();
    cp.n_ctx = cp.n_batch = cp.n_ubatch = 256;
    cp.n_threads = cp.n_threads_batch = 4;
    cp.offload_kqv = cp.op_offload = false;
    // Match qwen_readout's graph settings without reading any hidden vectors.
    cp.embeddings = true;
    cp.pooling_type = LLAMA_POOLING_TYPE_NONE;
    auto *ctx = llama_init_from_model(model, cp);
    require(ctx, "context initialization failed");
    auto *vocab = llama_model_get_vocab(model);
    std::array<llama_token, 6> ids{};
    std::cout << std::setprecision(9) << "{\"width\":" << width << ",\"ids\":[";
    for (size_t j = 0; j < ids.size(); ++j) {
        char label = static_cast<char>('A' + j);
        require(llama_tokenize(vocab, &label, 1, &ids[j], 1, false, false) == 1 &&
                ids[j] >= 0 && ids[j] < llama_vocab_n_tokens(vocab), "invalid letter token");
        if (j) std::cout << ',';
        std::cout << ids[j];
    }
    std::cout << "]}" << std::endl;

    int count = 0;
    std::string line;
    while (std::getline(std::cin, line)) {
        require(++count <= 256 && !line.empty() && line.size() <= 1024, "invalid prompt");
        std::array<llama_token, 256> tokens{};
        int n = llama_tokenize(vocab, line.data(), line.size(), tokens.data(),
                               tokens.size(), false, false);
        require(n > 0 && n <= 256, "invalid token count");
        llama_memory_clear(llama_get_memory(ctx), true);
        auto batch = llama_batch_get_one(tokens.data(), n);
        std::vector<int8_t> mask(n, 0);
        mask.back() = 1;
        batch.logits = mask.data();
        require(llama_decode(ctx, batch) == 0, "decode failed");
        const float *z = llama_get_logits_ith(ctx, -1);
        require(z, "missing final logits");
        std::cout << "{\"logits\":[";
        for (size_t j = 0; j < ids.size(); ++j) {
            require(std::isfinite(z[ids[j]]), "nonfinite logit");
            if (j) std::cout << ',';
            std::cout << z[ids[j]];
        }
        std::cout << "]}" << std::endl;
    }
    require(std::cin.eof() && std::cout.good(), "stream failure");
    llama_free(ctx);
    llama_model_free(model);
    llama_backend_free();
    return 0;
} catch (const std::exception &e) {
    std::cerr << e.what() << std::endl;
    return 1;
}
