// Offline llama.cpp bridge. Read a pinned Qwen3 Q8_0 snapshot, never write it.
// Protocol: metadata, then one output per bounded single-line prompt.
#include <llama.h>
#include <gguf.h>
#include <cmath>
#include <fstream>
#include <iostream>
#include <iomanip>
#include <stdexcept>
#include <string>
#include <vector>

static void check(bool ok) {
    if (!ok) throw std::runtime_error("invalid Qwen readout");
}
static void array(const float *x, int n) {
    std::cout << '[';
    for (int j=0;j<n;++j) {
        check(std::isfinite(x[j]));
        if (j) std::cout << ',';
        std::cout << x[j];
    }
    std::cout << ']';
}
int main(int argc, char **argv) try {
    check(argc==2);
    llama_log_set([](ggml_log_level level,const char *s,void *) {
        if (level==GGML_LOG_LEVEL_ERROR) std::cerr << s;
    },nullptr);
    llama_backend_init();
    auto *file=gguf_init_from_file(argv[1],{true,nullptr});
    check(file);
    constexpr int dim=2048;
    auto norm=gguf_find_tensor(file,"output_norm.weight");
    auto emb=gguf_find_tensor(file,"token_embd.weight");
    check(norm>=0 && emb>=0 && gguf_find_tensor(file,"output.weight")==-1);
    check(gguf_get_tensor_type(file,norm)==GGML_TYPE_F32 &&
          gguf_get_tensor_size(file,norm)==dim*sizeof(float) &&
          gguf_get_tensor_type(file,emb)==GGML_TYPE_Q8_0 &&
          gguf_get_tensor_ne(file,emb)[0]==dim);
    auto offset=gguf_get_data_offset(file)+gguf_get_tensor_offset(file,norm);
    auto start=gguf_get_data_offset(file)+gguf_get_tensor_offset(file,emb);
    auto vocab_size=gguf_get_tensor_ne(file,emb)[1];
    gguf_free(file);
    std::ifstream f(argv[1],std::ios::binary);
    std::vector<float> weights(dim);
    f.seekg(offset);
    check(bool(f.read(reinterpret_cast<char*>(weights.data()),dim*sizeof(float))));
    auto mp=llama_model_default_params();
    ggml_backend_dev_t devices[]={nullptr};
    mp.devices=devices;
    mp.n_gpu_layers=0;
    auto *model=llama_model_load_from_file(argv[1],mp);
    check(model && llama_model_n_embd(model)==dim);
    auto cp=llama_context_default_params();
    cp.n_ctx=256; cp.n_batch=256; cp.n_ubatch=256;
    cp.n_threads=4; cp.n_threads_batch=4;
    cp.offload_kqv=false; cp.op_offload=false;
    cp.embeddings=true; cp.pooling_type=LLAMA_POOLING_TYPE_NONE;
    auto *ctx=llama_init_from_model(model,cp);
    check(ctx);
    auto *vocab=llama_model_get_vocab(model);
    std::cout << std::setprecision(9) << "{\"offset\":" << offset << ",\"norm\":";
    array(weights.data(),dim);
    std::cout << ",\"rows\":[";
    std::vector<llama_token> ids(6);
    std::vector<char> raw(ggml_row_size(GGML_TYPE_Q8_0,dim));
    std::vector<float> row(dim);
    for(int j=0;j<6;++j){
        char label=char('A'+j);
        check(llama_tokenize(vocab,&label,1,&ids[j],1,false,false)==1);
        check(ids[j]>=0 && ids[j]<vocab_size);
        f.seekg(start+ids[j]*raw.size());
        check(bool(f.read(raw.data(),raw.size())));
        ggml_get_type_traits(GGML_TYPE_Q8_0)->to_float(raw.data(),row.data(),dim);
        if (j) std::cout << ',';
        array(row.data(),dim);
    }
    std::cout << "]}" << std::endl;
    std::string line;
    int count=0;
    while (std::getline(std::cin,line)){
        check(++count<=256 && !line.empty() && line.size()<=1024);
        std::vector<llama_token> tokens(256);
        int n=llama_tokenize(vocab,line.data(),line.size(),tokens.data(),tokens.size(),false,false);
        check(n>0 && n<=256);
        llama_memory_clear(llama_get_memory(ctx),true);
        auto batch=llama_batch_get_one(tokens.data(),n);
        std::vector<int8_t> mask(n,0); mask.back()=1; batch.logits=mask.data();
        check(llama_decode(ctx,batch)==0);
        auto *h=llama_get_embeddings_ith(ctx,-1);
        auto *z=llama_get_logits_ith(ctx,-1);
        check(h && z);
        float logits[6];
        for (int i=0;i<6;++i) logits[i]=z[ids[i]];
        std::cout << "{\"tokens\":" << n << ",\"logits\":";
        array(logits,6);
        std::cout << ",\"hidden\":";
        array(h,dim);
        std::cout << "}" << std::endl;
    }
    llama_free(ctx);
    llama_model_free(model);
    llama_backend_free();
    return 0;
} catch(const std::exception& e) {
    std::cerr << e.what() << std::endl;
    return 1;
}
